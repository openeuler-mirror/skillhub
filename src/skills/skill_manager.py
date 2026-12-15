"""SkillManager: orchestrates skill repo CRUD and discovery."""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import update

from src.ai.category_classifier import (
    CategoryClassificationError,
    LLMCategoryClassifier,
)
from src.core.config import get_settings
from src.models.orm import Skill, SkillVersion
from src.models.repository import (
    ContributorRepository,
    SecurityAuditRepository,
    SkillRepoRepository,
    SkillRepository,
)
from src.security.detector import SecurityDetector
from src.skills.config import (
    CATALOG_PLATFORMS,
    count_malformed_catalog_files,
    load_contributor_profiles,
)
from src.skills.license.runtime import build_checker
from src.skills.openeuler_sig import build_openeuler_repo_sig_mapping
from src.skills.schemas import SkillRepositoryRequest
from src.skills.skill_id import build_skill_id, extract_owner_repo
from src.skills.skill_parser import (
    as_optional_str,
    derive_skill_source,
    normalize_clone_url_for_git,
    normalize_git_clone_url,
)
from src.skills.skill_scanner import SkillScanner
from src.utils.git_operations import GitOperations

if TYPE_CHECKING:
    from src.models.orm import SkillRepoModel
    from src.skills.license.scanner import LicenseChecker

_logger = logging.getLogger(__name__)
settings = get_settings()

# catalog 同步删除的安全护栏：防止 catalog 解析异常（空/损坏）导致误删数据库。
# - 期望仓库为空（catalog 可能被清空/损坏）时跳过删除；
# - 拟删除数量超过绝对阈值或占比阈值时拒绝删除并要求人工确认。
MAX_CATALOG_REMOVAL_COUNT = 10
MAX_CATALOG_REMOVAL_RATIO = 0.5


class SkillDiscoverStatus:
    INIT = 'init'
    DISCOVERING = 'discovering'
    DONE = 'done'
    FAILED = 'failed'


@dataclass(slots=True)
class SkillManager:
    skill_repository: SkillRepository
    skill_repo_repository: SkillRepoRepository
    contributor_repository: ContributorRepository | None = None
    workspace_base: Path | None = None
    catalog_path: Path | None = None
    _git_ops: GitOperations = field(init=False, repr=False)
    _scanner: SkillScanner = field(init=False, repr=False)
    _openeuler_sig_by_repo_name: dict[str, str] | None = field(
        default=None,
        init=False,
        repr=False,
    )
    _contributor_profile_by_key: dict[tuple[str, str], dict[str, Any]] | None = field(
        default=None,
        init=False,
        repr=False,
    )
    # license 增量判定 checker：同一轮 discover 内复用（目录缓存/本地 clone 物化
    # 缓存跨仓库共享）；由 _ensure_license_checker 惰性构建，close() 释放。
    _license_checker: LicenseChecker | None = field(
        default=None, init=False, repr=False
    )
    # 是否已经尝试过初始化（无论成功与否）：避免每个仓库都重复拉取准入
    # 清单；初始化失败也置 True，本轮统一跳过增量判定，等下一轮扫描回填。
    _license_checker_ready: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.workspace_base is None:
            self.workspace_base = Path(settings.storage.local_path).expanduser().resolve()

        category_classifier: LLMCategoryClassifier | None = None
        security_detector: SecurityDetector | None = None
        try:
            category_classifier = LLMCategoryClassifier(self.catalog_path)
        except Exception as exc:
            _logger.warning('[Discover] Failed to initialize category classifier: %s', exc)

        try:
            detector = SecurityDetector()
            if detector.has_skillspector:
                security_detector = detector
            else:
                _logger.info('[Discover] SecurityDetector: skillspector not configured')
        except Exception as exc:
            _logger.warning('[Discover] SecurityDetector: Failed to initialize security detector: %s', exc)

        self._git_ops = GitOperations()
        self._scanner = SkillScanner(
            git_ops=self._git_ops,
            skill_repository=self.skill_repository,
            category_classifier=category_classifier,
            security_detector=security_detector,
            security_async_mode=True,
        )

    # ── Public API ─────────────────────────────────────────────────

    async def list_skill_repositories(self) -> list[SkillRepoModel]:
        return await self.skill_repo_repository.list_skill_repositories()

    async def rollback(self) -> None:
        """Restore the shared database session after a failed repository scan."""
        await self.skill_repository.session.rollback()

    async def _ensure_license_checker(self) -> LicenseChecker | None:
        """惰性构建本轮 discover 复用的 license checker。

        设计取舍：

        - **惰性**：不在 ``__post_init__`` 里构建，避免在事件循环中执行准入
          清单的网络拉取；第一次真正扫描仓库时才在线程池里加载。
        - **每轮复用**：checker 内部有目录级 LICENSE 缓存与本地 clone 物化
          缓存，跨仓库/跨 skill 复用可以显著降低大仓库的重复 I/O。
        - **失败降级**：清单不可用（网络抖动）时返回 None，扫描照常入库，
          license 字段保持 NULL，等待下一轮扫描回填；不能让 license
          增量判定失败阻断 discover 主流程。
        """
        if self._license_checker_ready:
            return self._license_checker
        # license_check.enabled=false 表示关闭 license 能力：discover 不做
        # 增量判定，也不加载准入清单（避免产生网络请求）。
        if not settings.license_check.enabled:
            self._license_checker_ready = True
            self._license_checker = None
            return None
        try:
            self._license_checker = await asyncio.to_thread(
                build_checker, None, required=False
            )
        except Exception:
            # build_checker(required=False) 正常不会抛错；这里兜底防止实现
            # 变化或未知异常把整个 discover 轮次打断。
            _logger.warning(
                '[Discover] license checker init failed; license pre-check skipped',
                exc_info=True,
            )
            self._license_checker = None
        self._license_checker_ready = True
        return self._license_checker

    async def close(self) -> None:
        """释放本轮 discover 持有的 license 资源（临时物化目录等）。

        由调度器/CLI 在一轮扫描结束时调用；失败只告警，不影响已完成的入库。
        """
        checker, self._license_checker = self._license_checker, None
        self._license_checker_ready = False
        self._scanner.license_checker = None
        if checker is not None:
            try:
                await asyncio.to_thread(checker.close)
            except Exception:
                _logger.warning('[Discover] failed to close license checker', exc_info=True)

    async def create_skill_repository(
        self, normalized_request: SkillRepositoryRequest, repo_name: str,
    ) -> SkillRepoModel:
        source, _ = derive_skill_source(normalized_request.url)
        return await self.skill_repo_repository.create_skill_repository(
            repo_name=repo_name,
            source=source,
            author=self._derive_catalog_author(normalized_request),
            branch=normalized_request.branch,
            url=normalized_request.url,
            local_path=None,
            skill_discover_status=SkillDiscoverStatus.INIT,
            platform=normalized_request.platform,
        )

    def _cleanup_local_clone(self, local_path: Any) -> None:
        """删除仓库的本地 clone 目录；失败仅告警。"""
        if not local_path:
            return
        path = Path(local_path)
        if path.is_dir():
            try:
                shutil.rmtree(path)
            except Exception as exc:
                _logger.warning(f'[Discover] Failed to clean up directory {path}: {exc}')

    async def delete_skill_repository(self, repository_id: str) -> None:
        stored = await self.get_repository_by_id(repository_id)
        # DB 删除成功后再清本地 clone 目录，失败时保持本地与 DB 一致
        await self.skill_repo_repository.delete_skill_repository(stored.id)
        self._cleanup_local_clone(stored.local_path)
        # 删除后重算统计值（contributors.skill_count / skill_repos.skill_num），
        # 内部容错，失败仅告警不影响删除结果
        await self._reconcile_skill_statistics()

    async def get_repository_by_id(self, repository_id: str) -> SkillRepoModel:
        repository = await self.skill_repo_repository.get_skill_repository_by_id(repository_id)
        if repository is None:
            raise KeyError(f'Skill repo {repository_id} not found')
        return repository

    # ── Discover from configured repo list ────────────────────────

    def _list_skill_paths(self, clone_dir: Path) -> list[str]:
        """List the scannable SKILL.md paths at HEAD for a cloned repo."""
        return self._git_ops.list_skill_paths_for_ref(clone_dir, 'HEAD')

    async def discover_configured_skill_repository(
        self,
        request: SkillRepositoryRequest,
        *,
        force: bool = False,
    ) -> SkillRepoModel | None:
        """Clone a repo and persist it only when a scannable skill is present.

        Returns ``None`` when no scannable ``SKILL.md`` exists and the repository
        has no persisted record. Existing records are deleted when their clone no
        longer contains a scannable skill.

        ``force`` 跳过「commit 未变」短路，强制执行一次完整扫描：用于数据
        缺行但 commit 已记录（异常状态）或在未改动远端时强制刷新。

        Clone and discovery errors propagate to the caller. The clone directory is
        retained for troubleshooting and reuse by a later scan.
        """
        normalized = self._normalize_repository_request(request)
        repo_name = self._derive_repo_name(normalized)
        clone_dir = self._local_repository_path(repo_name)
        # git 同步（clone/fetch）放到线程池执行，网络挂起时不再阻塞事件循环
        await asyncio.to_thread(
            self._sync_git_repository,
            clone_dir=clone_dir,
            clone_url=normalize_clone_url_for_git(normalized.url),
            branch=normalized.branch,
            repo_url=normalized.url,
        )

        skill_paths = await asyncio.to_thread(self._list_skill_paths, clone_dir)
        # URL 方式贡献（skill_paths 非空）只收录登记的 SKILL.md，其余不入库
        skill_path_filter: set[str] | None = None
        if normalized.skill_paths:
            skill_path_filter = set(normalized.skill_paths)
            skill_paths = [path for path in skill_paths if path in skill_path_filter]
        if not skill_paths:
            _logger.info(
                '[Discover] no scannable SKILL.md found in %s; retaining clone at %s',
                repo_name,
                clone_dir,
            )
            repository = await self.skill_repo_repository.get_skill_repository_by_repo_name(repo_name)
            if repository is not None:
                repository._removed_existing = True
                # 由于 skills / skill_versions 表对 skill_repos 有 ondelete="CASCADE" 外键（ orm.py ），
                # 删 repository 时其下所有 skill 记录会 级联删除
                await self.skill_repo_repository.delete_skill_repository(repository.id)
                if repository.author and self.contributor_repository is not None:
                    # 仓库删除后重新聚合该贡献者的 skill_count（同 author 的
                    # 其他仓库不受影响）；repo_url 传 None 保留已有值
                    await self.contributor_repository.upsert(
                        source=repository.source,
                        author=repository.author,
                        platform=repository.platform,
                        repo_url=None,
                        skill_count=await self.contributor_repository.count_skills(
                            repository.source, repository.author
                        ),
                    )
                return repository
            return None

        repository, created_new = await self._get_or_create_skill_repository(
            normalized,
            repo_name,
        )
        if not created_new:
            # 此前以直接采集方式（platform=''）收录的仓库，若后续在锚点目录中
            # 登记（platform='community'），即使 git 提交未变化，也必须迁移其
            # 列表来源字段（platform/source）。
            repository = await self._sync_catalog_source(repository, normalized)
            # force=True 时不比对 commit，直接进入扫描（数据缺口的逃生口）
            if not force and await asyncio.to_thread(
                self._is_commit_unchanged, repository, clone_dir,
            ):
                repository._unchanged = True
                return repository

        # Cache values needed by the error path before any commit/rollback can
        # expire the ORM instance, otherwise accessing them after rollback triggers
        # async lazy loading outside greenlet_spawn.
        repository_id_value = repository.id
        repository_name_value = repository.repo_name
        repository_skill_num = repository.skill_num

        await self._set_discovery_status(repository, SkillDiscoverStatus.DISCOVERING)
        try:
            refreshed = await self._discover_and_store_skills(
                repository,
                clone_dir=clone_dir,
                repo_name=repo_name,
                skill_paths=skill_paths,
                skill_path_filter=skill_path_filter,
                author=normalized.sig_name,
                skill_authors=normalized.skill_authors,
                skill_platforms=normalized.skill_platforms,
            )
        except Exception as exc:
            error_summary = self._git_ops.summarize_exception(exc)
            _logger.warning(
                '[Discover] Failed to discover skills from skill repo %s (%s): %s',
                repository_id_value, repository_name_value, error_summary,
            )
            await self.rollback()
            await self.skill_repo_repository.update_skill_repository(
                repository_id_value,
                skill_discover_status=SkillDiscoverStatus.FAILED,
                skill_num=repository_skill_num,
            )
            if isinstance(exc, CategoryClassificationError):
                raise
            raise ValueError(
                f'Failed to discover skills from skill repo {repository_id_value}: {error_summary}'
            ) from exc
        refreshed._created_new = created_new
        return refreshed

    # ── Internal: discovery orchestration ──────────────────────────

    async def _discover_and_store_skills(
        self,
        repo: SkillRepoModel,
        *,
        clone_dir: Path,
        repo_name: str,
        skill_paths: list[str] | None = None,
        skill_path_filter: set[str] | None = None,
        author: str | None = None,
        skill_authors: dict[str, str] | None = None,
        skill_platforms: dict[str, str] | None = None,
    ) -> SkillRepoModel:
        author = author or self._resolve_skill_author(repo.platform, repo_name)
        # 本轮 discover 第一次扫描仓库前构建/复用 license checker；不可用时
        # 返回 None，SkillScanner 自动跳过增量判定（字段留空，等待下一轮扫描回填）。
        self._scanner.license_checker = await self._ensure_license_checker()

        async def flush_batch(
            batch_latest: list[Skill], batch_versions: list[SkillVersion],
        ) -> None:
            # 单库分块增量落库：每扫满一批就 commit，end_time 取消时已扫部分已持久化，
            # 下一轮可借助 category/security 缓存续扫，而不是从头重扫。
            # SecurityAudit 行必须与 skill 同批落库：collector 只认 security_audits
            # 表里的 build_number，若只提交 skill 而审计行留到整库收尾，取消后这些
            # Jenkins 构建将永远无人收集（risk_score 无法回填），下一轮还会对同一
            # skill 重复触发新构建。
            await self.skill_repository.store_skills_and_versions(
                repo.id,
                batch_latest,
                batch_versions,
                commit=False,
                skip_removal=True,
            )
            await self._store_to_security_audits(batch_latest, batch_versions)
            await self.skill_repository.session.commit()
            # 审计行已随本批提交：清掉记录上的触发标记，避免整库收尾时
            # _store_to_security_audits 对已落库（可能已被 collector 收集）的
            # 审计行重复 upsert、重置 skillspector_collected。收尾只处理最后一批
            # 未flush的尾巴记录。
            for record in (*batch_latest, *batch_versions):
                record._security_audit_triggered = False
                record._security_audit_attempted = False

        async def flush_latest_batch(
            batch_latest: list[Skill], batch_versions: list[SkillVersion],
        ) -> None:
            await flush_batch(batch_latest, batch_versions)

        async def flush_tagged_batch(batch_tagged: list[SkillVersion]) -> None:
            # tag 版本同样分块增量落库（latest 为空，只 upsert 版本行）。
            await flush_batch([], batch_tagged)

        batch_size = get_settings().worker.discover.skill_batch_size
        latest_skills, tagged_skills, repository_commit_id, all_tags = await self._discover_skills(
            repo,
            clone_dir=clone_dir,
            author=author,
            skill_paths=skill_paths,
            skill_path_filter=skill_path_filter,
            skill_authors=skill_authors,
            skill_platforms=skill_platforms,
            on_latest_skill_batch=flush_latest_batch,
            on_tagged_skill_batch=flush_tagged_batch,
            skill_batch_size=batch_size,
        )
        # enterprise/personal 仓库 author 未显式传入（community 走 sig_name）时，
        # 用扫描结果里 URL 推导的 author 兜底，保证 skill_repos.author 与
        # contributors 表对全部 platform 都有值
        if not author and latest_skills:
            author = next(
                (skill.author for skill in latest_skills if skill.author), None
            )
        _logger.info(
            '[Discover] scan completed for %s: latest_skills=%d, tagged_skills=%d, '
            'security_cache_hits=%d, security_audits_submitted=%d, security_audits_pending=%d',
            repo.repo_name, len(latest_skills), len(tagged_skills),
            self._scanner._security_cache_hits,
            self._scanner._security_audit_submitted,
            self._scanner._security_audit_pending,
        )
        unique_skill_count = self._count_unique_skills(latest_skills)
        await self.skill_repository.store_skills_and_versions(
            repo.id,
            latest_skills,
            tagged_skills,
            commit=False,
            all_tags=all_tags,
        )
        await self._store_to_security_audits(
            latest_skills,
            tagged_skills,
        )
        # 逐 skill 聚合 contributor：platform / author / source 取自每个 skill，
        # 而非仓库级 repo.platform / 单一 author。local_skills 自扫描（仓库级
        # platform=None）下一个仓库会混合 community/enterprise/personal 多个
        # 作者，逐 skill 才能让每个贡献者落到正确的 platform（否则个人贡献者
        # platform 落空，贡献者广场按 platform 过滤时会漏掉）。
        # profile 字段取自 openEuler-skills catalog 各 platform 的 skill.yaml。
        if self.contributor_repository is not None and latest_skills:
            seen_contributors: set[tuple[str, str]] = set()
            for skill in latest_skills:
                skill_source = as_optional_str(skill.source)
                skill_author = as_optional_str(skill.author)
                skill_platform = as_optional_str(skill.platform)
                if not skill_source or not skill_author:
                    continue
                dedup_key = (skill_source, skill_author)
                if dedup_key in seen_contributors:
                    continue
                seen_contributors.add(dedup_key)
                profile = self._contributor_profile(skill_platform, skill_author)
                # skill_count 从 skills 表实时聚合该 author 名下全部可见 skill
                # （含同 author 的其他仓库），避免多仓库 upsert 互相覆盖单仓库扫描值
                contributor_skill_count = await self.contributor_repository.count_skills(
                    skill_source, skill_author
                )
                await self.contributor_repository.upsert(
                    source=skill_source,
                    author=skill_author,
                    platform=skill_platform,
                    repo_url=repo.url,
                    skill_count=contributor_skill_count,
                    name=profile.get('name'),
                    description=profile.get('description'),
                    git_profile=profile.get('git_profile'),
                    website=profile.get('website'),
                    commit=False,
                )
        repository = await self.skill_repo_repository.update_skill_repository(
            repo.id,
            repository_commit_id=repository_commit_id,
            skill_discover_status=SkillDiscoverStatus.DONE,
            skill_num=unique_skill_count,
            author=author,
        )
        await self._reconcile_skill_statistics()
        return repository

    async def _reconcile_skill_statistics(self) -> None:
        """扫描落库后按 skills 表实际数据重算统计值。

        修正三类漂移：skill 被删除后 contributors.skill_count /
        skill_repos.skill_num 的残留、多作者仓库只刷新单一 author 的
        contributors 行、以及手工直改 skills 表造成的偏差。统计口径
        与扫描写入一致（contributors 走字段完备 is_complete 且未下架 is_soft_deleted=false
        的可见口径，skill_repos 走仓库下 skill 行数），因此不会与扫描互相翻转。
        失败仅告警，不影响已提交的扫描结果。
        """
        try:
            corrected_contributors = 0
            if self.contributor_repository is not None:
                corrected_contributors = (
                    await self.contributor_repository.reconcile_skill_counts()
                )
            corrected_repos = await self.skill_repo_repository.reconcile_skill_nums()
            if corrected_contributors or corrected_repos:
                _logger.info(
                    '[Discover] statistics reconciled after scan: '
                    'contributors=%d, skill_repos=%d',
                    corrected_contributors,
                    corrected_repos,
                )
        except Exception as exc:
            _logger.warning('[Discover] Failed to reconcile skill statistics after scan: %s', exc)

    async def hide_removed_catalog_repos(
        self,
        requests: list[SkillRepositoryRequest],
        platforms: list[str] | None = None,
    ) -> int:
        """同步隐藏 catalog 中已消失的仓库及其技能（软删除），返回隐藏的仓库数。

        按 (platform, author, repo_name) 求交集：数据库中在 catalog 期望集合
        外的组合即已下架。author 口径与扫描写入 skill_repos.author 一致。

        ``platforms``（worker 的 ``worker.discover.platforms``）把删除差集限定
        在本次实际扫描的渠道内；``None`` / 空列表表示不限制（覆盖全部渠道），
        避免「只扫 personal 测试时把 community/enterprise 仓库误判为已下架」。

        软隐藏下 skill / skill_versions 行全部保留，仅把名下 skills 与
        skill_repos 的 ``is_soft_deleted`` 置 true（由 ``soft_delete_skill_repositories``
        实现）；隐藏后重算统计值（contributors.skill_count / skill_repos.skill_num），
        孤儿作者不在此步物理清理。
        """
        # 保守守卫：catalog 存在解析失败（损坏/空/非 dict）的 skill.yaml 时，
        # 无法区分「真被删除」与「解析失败漏读」，跳过删除以免误删。
        if self.catalog_path is not None:
            skipped_files = count_malformed_catalog_files(self.catalog_path)
            if skipped_files > 0:
                _logger.warning(
                    '[Discover] catalog removal sync skipped: %d malformed/unparsable '
                    'skill.yaml file(s) in catalog; refusing to delete repos to avoid '
                    'false removal',
                    skipped_files,
                )
                return 0

        active_platforms = set(platforms) if platforms else set(CATALOG_PLATFORMS)
        expected_keys: set[tuple[str, str | None, str]] = set()
        for request in requests:
            if request.platform not in active_platforms:
                continue
            normalized = self._normalize_repository_request(request)
            expected_keys.add(
                (
                    normalized.platform,
                    self._derive_catalog_author(normalized),
                    self._derive_repo_name(normalized),
                )
            )

        # 守卫 1：catalog 未解析出任何期望仓库时跳过删除。
        # catalog 空/损坏（或 personal/ 目录整目录丢失）会把 requests 降级为空，
        # 此时差集会把库中所有 catalog 仓库误判为「已消失」，必须拦下。
        if not expected_keys:
            _logger.warning(
                '[Discover] catalog removal sync skipped: no catalog repos parsed '
                '(requests=%d); catalog may be empty or corrupt, refusing to delete',
                len(requests),
            )
            return 0

        repos = await self.skill_repo_repository.list_skill_repositories()
        removed = [
            repo for repo in repos
            if repo.platform in active_platforms
            and (repo.platform, repo.author, repo.repo_name) not in expected_keys
        ]
        if not removed:
            return 0

        # 守卫 2：拟删除数量超过绝对阈值或占比阈值时拒绝删除并要求人工确认，
        # 防止 catalog 大面积骤降（解析异常）导致一次性误删大量仓库。
        catalog_total = sum(1 for r in repos if r.platform in active_platforms)
        removal_count = len(removed)
        if removal_count > MAX_CATALOG_REMOVAL_COUNT or (
            catalog_total > 0 and removal_count / catalog_total > MAX_CATALOG_REMOVAL_RATIO
        ):
            _logger.error(
                '[Discover] catalog removal sync aborted: %d repo(s) exceed safety '
                'threshold (max_count=%d, max_ratio=%.0f%%, catalog_total=%d); '
                'refusing to delete, manual review required',
                removal_count,
                MAX_CATALOG_REMOVAL_COUNT,
                MAX_CATALOG_REMOVAL_RATIO * 100,
                catalog_total,
            )
            return 0

        removed_ids = [repo.id for repo in removed]
        _logger.info(
            '[Discover] syncing catalog removals: hiding %d repo(s) %s',
            len(removed_ids),
            [repo.repo_name for repo in removed],
        )
        await self.skill_repo_repository.soft_delete_skill_repositories(removed_ids)

        # 隐藏后重算统计值；软隐藏下 skill 行仍在，孤儿作者不在此步物理清理
        await self._reconcile_skill_statistics()
        _logger.info(
            '[Discover] catalog removal sync done: repos_hidden=%d',
            len(removed_ids),
        )
        return len(removed_ids)

    async def hide_removed_catalog_skills(
        self, requests: list[SkillRepositoryRequest]
    ) -> int:
        """同步隐藏（软删除） catalog 中已撤销登记的单 Skill（URL / local_skills 条目移除）。

        对每条「部分扫描」请求（``skill_paths`` 非空：``skills[].skill_url``
        单 Skill 与 ``local_skills`` 原文件方式），按同一口径推导该仓库期望
        存在的 skill_id 集合，隐藏仓库下不属于集合的 skill（仅把 ``is_soft_deleted``
        置 true，行与 version / security_audits / download_history 软关联均保留）。
        整仓移除由 ``hide_removed_catalog_repos`` 负责；整仓请求（skill_paths=None）
        在这里跳过——它是全量扫描，store 的 diff 已覆盖。
        返回隐藏的 skill 行数。
        """

        # 保守守卫：catalog 存在解析失败的 skill.yaml 时跳过删除，避免因
        # 部分贡献条目漏读而误删仍应保留的单 Skill。
        if self.catalog_path is not None:
            skipped_files = count_malformed_catalog_files(self.catalog_path)
            if skipped_files > 0:
                _logger.warning(
                    '[Discover] catalog removal sync skipped: %d malformed/unparsable '
                    'skill.yaml file(s) in catalog; refusing to delete revoked skills',
                    skipped_files,
                )
                return 0

        hidden = 0
        for request in requests:
            if not request.skill_paths:
                continue
            normalized = self._normalize_repository_request(request)
            repo_name = self._derive_repo_name(normalized)
            repository = await self.skill_repo_repository.get_skill_repository_by_repo_name(repo_name)
            if repository is None:
                continue
            source, _ = derive_skill_source(normalized.url)
            owner_repo = extract_owner_repo(normalized.url)
            expected_skill_ids = {
                build_skill_id(source, owner_repo, path)
                for path in normalized.skill_paths
            }
            removed = await self.skill_repository.soft_delete_skills_not_in_skill_ids(
                repository.id, expected_skill_ids
            )
            if removed:
                hidden += removed
                _logger.info(
                    '[Discover] hidden %d revoked skill(s) from %s',
                    removed,
                    repo_name,
                )
        if hidden:
            await self._reconcile_skill_statistics()
        return hidden

    def _contributor_profile(self, platform: str | None, author: str) -> dict[str, Any]:
        """Lookup catalog profile fields (name/description/git_profile) for a contributor.

        Lazily loads all profiles from the openEuler-skills catalog
        (community/enterprise/personal skill.yaml) and indexes them by
        (platform, author). Returns an empty dict when the catalog is
        unavailable or the contributor is not registered.
        """
        if self.catalog_path is None:
            return {}
        if self._contributor_profile_by_key is None:
            try:
                profiles = load_contributor_profiles(self.catalog_path)
                self._contributor_profile_by_key = {
                    (p['platform'], p['author']): p for p in profiles
                }
                _logger.info(
                    '[Discover] Loaded contributor profiles from catalog: %d entries',
                    len(self._contributor_profile_by_key),
                )
            except Exception as exc:
                _logger.warning(
                    '[Discover] Failed to load contributor profiles from catalog %s: %s',
                    self.catalog_path,
                    exc,
                )
                self._contributor_profile_by_key = {}
        return self._contributor_profile_by_key.get((platform or '', author), {})

    async def _discover_skills(
        self,
        repo: SkillRepoModel,
        *,
        clone_dir: Path,
        author: str | None,
        skill_paths: list[str] | None = None,
        skill_path_filter: set[str] | None = None,
        skill_authors: dict[str, str] | None = None,
        skill_platforms: dict[str, str] | None = None,
        on_latest_skill_batch: Callable[[list[Skill], list[SkillVersion]], Awaitable[None]] | None = None,
        on_tagged_skill_batch: Callable[[list[SkillVersion]], Awaitable[None]] | None = None,
        skill_batch_size: int = 25,
    ) -> tuple[list[Skill], list[SkillVersion], str | None]:
        clone_url = normalize_clone_url_for_git(repo.url)
        repository_git_metadata = await asyncio.to_thread(
            self._git_ops.collect_repository_git_metadata,
            clone_dir,
            clone_url,
            repo.url,
        )
        _logger.info(
            '[Discover] git metadata collected for %s, latest_tags: %s',
            repo.repo_name,
            repository_git_metadata.get('latest_tags', []),
        )

        detected_branch: str | None = None
        if repo.branch is None:
            detected_branch = await asyncio.to_thread(
                self._git_ops.get_cloned_repo_branch, clone_dir,
            )
        repo = await self.skill_repo_repository.update_skill_repository(
            repo.id,
            branch=detected_branch,
            local_path=str(clone_dir),
            commit=False,
        )
        repository_commit_id = as_optional_str(repository_git_metadata.get('commit_id'))
        all_tags = repository_git_metadata.get('all_tags') or []
        latest_skills, tagged_skills = await self._scanner.start_scan(
            repo=repo,
            repo_root=clone_dir,
            repository_git_metadata=repository_git_metadata,
            author=author,
            skill_paths=skill_paths,
            skill_path_filter=skill_path_filter,
            skill_authors=skill_authors,
            skill_platforms=skill_platforms,
            on_latest_skill_batch=on_latest_skill_batch,
            on_tagged_skill_batch=on_tagged_skill_batch,
            skill_batch_size=skill_batch_size,
        )
        return latest_skills, tagged_skills, repository_commit_id, all_tags

    async def _store_to_security_audits(
        self,
        latest_skills: list[Skill],
        tagged_skills: list[SkillVersion],
    ) -> None:
        """Create ``SecurityAudit`` records for async-triggered skills.

        触发失败（Jenkins 不可达等）的记录同样落库 risk_level=unknown，
        与 API 审计路径（SecurityService.audit_skill）保持一致，
        保证审计链路故障时审计状态仍可观测。
        """
        records: list[Skill | SkillVersion] = [*latest_skills, *tagged_skills]
        # Records without a database id were never persisted (e.g. dropped as
        # skill_id duplicates); writing their audit would violate the
        # resource_id NOT NULL constraint and fail the whole transaction.
        pending = [
            record for record in records
            if (
                self._has_new_security_audit(record)
                or self._has_attempted_security_audit(record)
            )
            and record.id is not None
        ]

        if not pending:
            return

        audit_repo = SecurityAuditRepository(self.skill_repository.session)
        entries = [
            (
                record.id,
                {
                    'resource_type': 'skill',
                    'resource_id': record.id,
                    'version': record.version,
                    'commit_id': record.commit_id,
                    'audit_type': 'skillspector',
                    'risk_level': 'unknown',
                    'risk_signals': [],
                    'details': dict(record.extra_metadata['security_audit']),
                },
            )
            for record in pending
        ]
        await audit_repo.upsert_many_by_resource('skill', entries)

        _logger.info('[Discover] SecurityDetector: Upserted %d SecurityAudit records', len(pending))

    @staticmethod
    def _has_new_security_audit(record: Skill | SkillVersion) -> bool:
        """Return whether this scan triggered a new audit for the record."""
        return bool(getattr(record, '_security_audit_triggered', False))

    @staticmethod
    def _has_attempted_security_audit(record: Skill | SkillVersion) -> bool:
        """Return whether an async audit was attempted even if trigger failed."""
        return bool(getattr(record, '_security_audit_attempted', False))

    # ── Internal: helpers ──────────────────────────────────────────

    def _local_repository_path(self, repo_name: str) -> Path:
        return self.workspace_base / 'skill-repositories' / repo_name

    def _sync_git_repository(
        self,
        *,
        clone_dir: Path,
        clone_url: str,
        branch: str | None,
        repo_url: str | None,
    ) -> None:
        if clone_dir.is_dir() and (clone_dir / '.git').exists():
            _logger.info('[Discover] updating skill repo: %s', clone_dir)
            self._git_ops.update_existing_repository(
                clone_dir, clone_url,
                branch=branch, repo_url=repo_url,
            )
            return

        if clone_dir.exists():
            _logger.info('[Discover] removing non-git directory before clone: %s', clone_dir)
            shutil.rmtree(clone_dir)
        _logger.info('[Discover] cloning skill repo: %s', clone_dir)
        clone_dir.mkdir(parents=True, exist_ok=True)
        self._git_ops.clone_repository(
            clone_dir, clone_url,
            branch=branch, repo_url=repo_url,
        )

    async def _get_or_create_skill_repository(
        self,
        normalized_request: SkillRepositoryRequest,
        repo_name: str,
    ) -> tuple[SkillRepoModel, bool]:
        existing_repository = await self.skill_repo_repository.get_skill_repository_by_repo_name(repo_name)
        if existing_repository is not None:
            _logger.info(
                f'[Discover] Skill repo already exists, "{repo_name}": "{existing_repository.id}", skipping creation'
            )
            return existing_repository, False

        repository = await self.create_skill_repository(normalized_request, repo_name)
        return repository, True

    async def _sync_catalog_source(
        self,
        repo: SkillRepoModel,
        normalized_request: SkillRepositoryRequest,
    ) -> SkillRepoModel:
        """将 skill_repos / skills 的目录视图字段刷新，并复位下架标志。

        此前通过直接采集方式（``discover --url``，platform 为空）收录的仓库，
        若后续在锚点目录中登记（如 ``platform='community'``），则下一次采集时
        必须迁移其 ``platform``/``source`` 字段，即使 git 提交未变化也是如此。
        否则技能列表会一直显示旧来源，直到仓库内容发生变化。

        author 也在此处一并按目录口径（``_derive_catalog_author``）写入：它由
        URL owner / sig_name 确定性推导，不依赖扫描结果。提前写入可避免扫描
        失败或被 end_time 截断时 author 留空，进而被 ``hide_removed_catalog_repos``
        的差集误判为「已下架」。凡是在本轮 catalog 中被扫描到的仓库即视为「在
        目录中」，同步时把仓库及其名下 skills 的 ``is_soft_deleted`` 复位为 false，
        使之前被误软删的仓库能自动恢复。
        """
        target_source: str | None = None
        try:
            target_source, _ = derive_skill_source(normalized_request.url)
        except ValueError:
            _logger.warning(
                '[Discover] cannot derive source for %s from %s; source migration skipped',
                repo.repo_name,
                normalized_request.url,
            )
        target_platform = normalized_request.platform
        target_author = self._derive_catalog_author(normalized_request)

        current_source = getattr(repo, 'source', None)
        current_platform = getattr(repo, 'platform', None)
        current_author = getattr(repo, 'author', None)
        was_soft_deleted = bool(getattr(repo, 'is_soft_deleted', False))

        source_changed = bool(target_source) and target_source != current_source
        platform_changed = bool(target_platform) and target_platform != current_platform
        author_changed = bool(target_author) and target_author != current_author
        if not (source_changed or platform_changed or author_changed or was_soft_deleted):
            return repo

        _logger.info(
            '[Discover] syncing catalog identity for %s: source %r -> %r, '
            'platform %r -> %r, author %r -> %r, unsoft_delete=%s',
            repo.repo_name,
            current_source,
            target_source if source_changed else current_source,
            current_platform,
            target_platform if platform_changed else current_platform,
            current_author,
            target_author if author_changed else current_author,
            was_soft_deleted,
        )

        repo_values: dict[str, Any] = {}
        skill_values: dict[str, Any] = {}
        if source_changed:
            repo_values['source'] = target_source
            skill_values['source'] = target_source
        if platform_changed:
            repo_values['platform'] = target_platform
            skill_values['platform'] = target_platform
        if author_changed:
            repo_values['author'] = target_author

        await self.skill_repo_repository.update_skill_repository(
            repo.id,
            commit=False,
            is_soft_deleted=False if was_soft_deleted else None,
            **repo_values,
        )
        if was_soft_deleted:
            # 仓库回到 catalog 后，恢复其名下 skills 的可见性（skill_versions
            # 无 is_soft_deleted 列，无需处理）。
            await self.skill_repository.session.execute(
                update(Skill)
                .where(Skill.skill_repo_id == repo.id)
                .values(is_soft_deleted=False)
            )
        if skill_values:
            await self.skill_repository.session.execute(
                update(Skill)
                .where(Skill.skill_repo_id == repo.id)
                .values(**skill_values)
            )
            await self.skill_repository.session.execute(
                update(SkillVersion)
                .where(SkillVersion.skill_repo_id == repo.id)
                .values(**skill_values)
            )
        await self.skill_repository.session.commit()
        return await self.get_repository_by_id(repo.id)

    def _is_commit_unchanged(
        self,
        repo: SkillRepoModel,
        clone_dir: Path,
    ) -> bool:
        current_commit_id = self._git_ops.get_repository_head_commit_id(clone_dir)
        stored_commit_id = as_optional_str(getattr(repo, 'repository_commit_id', None))
        return bool(current_commit_id and stored_commit_id == current_commit_id)

    def _resolve_skill_author(self, platform: str | None, repo_name: str) -> str | None:
        if platform == 'community':
            return self._get_openeuler_sig_name(repo_name)
        return None

    @staticmethod
    def _count_unique_skills(skills: list[Skill]) -> int:
        """统计可见（is_complete 且未下架 is_soft_deleted=false）的 unique skill 数。

        与 ``SkillRepository.reconcile_skill_nums`` 的可见口径一致，避免扫描
        写入值与统计重算互相翻转。
        """
        return len(
            {
                str(skill.skill_id).strip()
                for skill in skills
                if getattr(skill, 'skill_id', None)
                and getattr(skill, 'is_complete', False)
                and not getattr(skill, 'is_soft_deleted', False)
            }
        )

    async def _set_discovery_status(
        self,
        repo: SkillRepoModel,
        status: str,
    ) -> None:
        await self.skill_repo_repository.update_skill_repository(
            repo.id, skill_discover_status=status, skill_num=repo.skill_num,
        )

    @staticmethod
    def _normalize_repository_request(
        request: SkillRepositoryRequest,
    ) -> SkillRepositoryRequest:
        branch = request.branch.strip() if request.branch is not None else None
        url = (
            normalize_git_clone_url(request.url.strip())
            if request.url is not None
            else None
        )
        if not url:
            raise ValueError('git skill repos require url')
        platform = request.platform.strip() if request.platform is not None else None
        sig_name = request.sig_name.strip() if request.sig_name else None
        skill_paths = (
            [path.strip() for path in request.skill_paths if path.strip()]
            if request.skill_paths
            else None
        )
        skill_authors = (
            {path.strip(): str(val).strip() for path, val in request.skill_authors.items()
             if path.strip() and str(val).strip()}
            if request.skill_authors
            else None
        )
        skill_platforms = (
            {path.strip(): str(val).strip() for path, val in request.skill_platforms.items()
             if path.strip() and str(val).strip()}
            if request.skill_platforms
            else None
        )
        return SkillRepositoryRequest(
            branch=branch,
            url=url,
            platform=platform,
            sig_name=sig_name,
            skill_paths=skill_paths or None,
            skill_authors=skill_authors or None,
            skill_platforms=skill_platforms or None,
        )

    @staticmethod
    def _derive_repo_name(request: SkillRepositoryRequest) -> str:
        name = request.url
        for prefix in ('https://', 'http://'):
            if name.startswith(prefix):
                name = name[len(prefix):]
        name = name.removesuffix('.git')
        name = name.replace('/', '_')
        return name

    @staticmethod
    def _derive_catalog_author(request: SkillRepositoryRequest) -> str | None:
        """catalog 仓库的期望 author 口径，与扫描写入 skill_repos.author 一致。

        community 归属 SIG 目录名（sig_name）；enterprise/personal 取仓库 URL
        的 owner 段（扫描时 skill.author 的 URL 兜底口径 derive_skill_source）。
        """
        if request.platform == 'community':
            return request.sig_name
        try:
            _, owner = derive_skill_source(request.url)
            return owner
        except ValueError:
            return None

    def _get_openeuler_sig_name(self, repo_name: str) -> str | None:
        if self._openeuler_sig_by_repo_name is None:
            try:
                self._openeuler_sig_by_repo_name = build_openeuler_repo_sig_mapping()
                _logger.info(
                    "[Discover] Loaded openEuler SIG mapping: repos=%s",
                    len(self._openeuler_sig_by_repo_name),
                )
            except Exception as exc:
                _logger.warning(
                    "[Discover] Failed to load openEuler SIG mapping; continuing without SIG author: %s",
                    self._git_ops.summarize_exception(exc),
                )
                self._openeuler_sig_by_repo_name = {}
        return self._openeuler_sig_by_repo_name.get(repo_name)

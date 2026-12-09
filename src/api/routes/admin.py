import json

from fastapi import APIRouter, Depends
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.auth import require_admin_token
from src.core.database import get_db
from src.jobs.remediation import run_remediation_and_save
from src.models.orm import Skill
from src.models.repository import SkillRepoRepository, SkillRepository
from src.skills.discover_result import resolve_discover_result_dir

router = APIRouter()

# worker 各后台任务结果文件的前缀（<prefix>-<ts>.json，按日期子目录归档）
_RESULT_PREFIXES = ("discover", "remediation", "license-relicensing", "audit-review")

# 未完备判定（与 src/skills/skill_readiness.py 的 is_skill_complete 对齐）：
# 字段缺失（risk_score / category）归“未完备”；字段完备但 license_compliant == 0
# 归“检查不通过”。二者互斥，合并即为原“未准备好展示”全集。
# license_compliant 为 NULL（未检查）不拦截。
_INCOMPLETE_EXPR = or_(
    Skill.risk_score.is_(None),
    Skill.category.is_(None),
    Skill.category == "",
)
_LICENSE_FAILED_EXPR = and_(
    Skill.risk_score.is_not(None),
    Skill.category.is_not(None),
    Skill.category != "",
    Skill.license_compliant == 0,
)
_NOT_READY_EXPR = or_(_INCOMPLETE_EXPR, _LICENSE_FAILED_EXPR)
_READY_EXPR = and_(
    Skill.risk_score.is_not(None),
    Skill.category.is_not(None),
    Skill.category != "",
    or_(Skill.license_compliant.is_(None), Skill.license_compliant != 0),
)


def _gaps(skill: Skill) -> list[str]:
    """缺失字段 key 列表：risk_score / category。

    license 不合规（license_compliant == 0）不属于“缺字段”，由“合规”列单独展示，
    不混入 gaps。
    """
    gaps: list[str] = []
    if skill.risk_score is None:
        gaps.append("risk_score")
    if skill.category is None or not skill.category.strip():
        gaps.append("category")
    return gaps


def _skill_to_dict(skill: Skill, include_gaps: bool = False) -> dict:
    d = {
        "skill_id": skill.skill_id,
        "name": skill.name,
        "category": skill.category,
        "risk_score": skill.risk_score,
        "license": skill.license,
        "license_compliant": skill.license_compliant,
        "is_complete": skill.is_complete,
        "source": skill.source,
        "repo_url": skill.repo_url,
        "updated_at": skill.updated_at.isoformat(timespec="seconds") if skill.updated_at else None,
    }
    if include_gaps:
        d["gaps"] = _gaps(skill)
    return d


@router.post(
    "/purge-soft-deleted",
    dependencies=[Depends(require_admin_token)],
)
async def purge_soft_deleted(db: AsyncSession = Depends(get_db)) -> dict:
    """物理删除已软删除（is_soft_deleted=true）的仓库与 skill 及其级联/软关联数据。

    软删除仅做隐藏标记、保留行与关联以便审计/恢复；此接口做真正的物理清理。
    """
    repo_repo = SkillRepoRepository(db)
    skill_repo = SkillRepository(db)

    repositories_purged = await repo_repo.purge_soft_deleted_skill_repositories()
    skills_purged = await skill_repo.purge_soft_deleted_skills()

    return {
        "skill_repositories_purged": repositories_purged,
        "skills_purged": skills_purged,
    }


@router.post(
    "/remediate",
    dependencies=[Depends(require_admin_token)],
)
async def remediate() -> dict:
    """触发一轮整批补齐（remediation），补跑衍生字段缺口。

    依次执行 orphan_cleanup → security（risk_score 缺口重触发审计）→
    category（空分类补跑 LLM）→ embedding（缺失向量补建）。security 为异步
    触发 Jenkins、评分稍后由 collector 回填；category / embedding 同步完成。
    各任务统计与耗时随结果返回，同时落盘 remediation-<ts>.json。
    """
    result = await run_remediation_and_save()
    return result or {}


@router.get(
    "/results",
    dependencies=[Depends(require_admin_token)],
)
async def latest_results() -> dict:
    """返回 worker 各后台任务（discover/remediation/license/audit）最新一轮结果 JSON。

    结果文件落盘于 worker.result_dir（留空则 storage.local_path/logs），按
    ``<prefix>-YYYYMMDD-HHMMSS.json`` 命名并归档到日期子目录。此接口对每个前缀
    取修改时间最新的一个文件，返回其内容与路径，供前端分 tab 查看。
    """
    root = resolve_discover_result_dir("")
    latest: dict[str, dict] = {}
    for prefix in _RESULT_PREFIXES:
        files = sorted(root.rglob(f"{prefix}-*.json"), key=lambda p: p.stat().st_mtime)
        if not files:
            latest[prefix] = {"path": None, "mtime": None, "content": None}
            continue
        path = files[-1]
        try:
            content = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            content = None
        latest[prefix] = {
            "path": str(path),
            "mtime": path.stat().st_mtime,
            "content": content,
        }
    return latest


@router.get("/summary", dependencies=[Depends(require_admin_token)])
async def admin_summary(db: AsyncSession = Depends(get_db)) -> dict:
    """skill 治理统计（总数/软删除/未完备/完备），口径与治理页一致。"""
    total = await db.scalar(select(func.count()).select_from(Skill)) or 0
    soft_deleted = (
        await db.scalar(
            select(func.count()).select_from(Skill).where(Skill.is_soft_deleted.is_(True))
        )
        or 0
    )
    incomplete = (
        await db.scalar(
            select(func.count())
            .select_from(Skill)
            .where(Skill.is_soft_deleted.is_(False), _INCOMPLETE_EXPR)
        )
        or 0
    )
    license_failed = (
        await db.scalar(
            select(func.count())
            .select_from(Skill)
            .where(Skill.is_soft_deleted.is_(False), _LICENSE_FAILED_EXPR)
        )
        or 0
    )
    not_complete = (
        await db.scalar(
            select(func.count())
            .select_from(Skill)
            .where(Skill.is_soft_deleted.is_(False), _NOT_READY_EXPR)
        )
        or 0
    )
    complete = (
        await db.scalar(
            select(func.count())
            .select_from(Skill)
            .where(Skill.is_soft_deleted.is_(False), _READY_EXPR)
        )
        or 0
    )
    return {
        "total": total,
        "soft_deleted": soft_deleted,
        "incomplete": incomplete,
        "license_failed": license_failed,
        "not_complete": not_complete,
        "complete": complete,
    }


@router.get("/unready", dependencies=[Depends(require_admin_token)])
async def admin_unready(db: AsyncSession = Depends(get_db)) -> list[dict]:
    """未完备（缺 risk_score / category 字段）的活跃 skill 列表。"""
    result = await db.execute(
        select(Skill)
        .where(Skill.is_soft_deleted.is_(False), _INCOMPLETE_EXPR)
        .order_by(Skill.updated_at.desc().nulls_last())
    )
    return [_skill_to_dict(s, include_gaps=True) for s in result.scalars().all()]


@router.get("/license-failed", dependencies=[Depends(require_admin_token)])
async def admin_license_failed(db: AsyncSession = Depends(get_db)) -> list[dict]:
    """检查不通过（字段完备但 license_compliant == 0）的活跃 skill 列表。"""
    result = await db.execute(
        select(Skill)
        .where(Skill.is_soft_deleted.is_(False), _LICENSE_FAILED_EXPR)
        .order_by(Skill.updated_at.desc().nulls_last())
    )
    return [_skill_to_dict(s, include_gaps=True) for s in result.scalars().all()]


@router.get("/soft-deleted", dependencies=[Depends(require_admin_token)])
async def admin_soft_deleted(db: AsyncSession = Depends(get_db)) -> list[dict]:
    """已软删除（隐藏）的 skill 列表。"""
    result = await db.execute(
        select(Skill)
        .where(Skill.is_soft_deleted.is_(True))
        .order_by(Skill.updated_at.desc().nulls_last())
    )
    return [_skill_to_dict(s, include_gaps=True) for s in result.scalars().all()]

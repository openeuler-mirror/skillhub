"""按可见口径回填 skills.is_complete 并重算贡献者 / 仓库统计。

背景
----
``skills.is_complete`` 是「字段完备」的物化结果，由
``src/skills/skill_readiness.is_skill_complete`` 定义：``risk_score``、
``category`` 非空，且 ``license_compliant`` 未判为不合规（NULL 不拦截）。

存量行可能停留在 false，原因是：

- 数据早于可见性口径引入，016 的回填未覆盖到（或之后被扫描整行重写覆盖）；
- 扫描写入时 ``risk_score``/``category`` 尚未补全，先落 false，而后续
  security / category 补跑只更新「字段为 NULL」的行，已有值的行不会被重算。

结果就是「字段齐全但 is_complete=false」的行永久不可见：列表/搜索/贡献者
都按 ``is_complete`` 过滤，``contributors.skill_count`` 聚合出来全是 0，
贡献者接口返回空列表。本迁移把三步固化，幂等（重复执行结果不变）：

1. 按判定函数同一口径重算 ``skills.is_complete``；
2. 按可见口径重算 ``contributors.skill_count``（与
   ``ContributorRepository.reconcile_skill_counts`` 一致）；
3. 按可见口径重算 ``skill_repos.skill_num``（与
   ``SkillRepository.reconcile_skill_nums`` 一致）。

口径必须与运行期聚合完全一致（``is_complete AND NOT is_soft_deleted``），
否则扫描/自愈与本迁移会互相翻转统计值。
"""

from collections.abc import Sequence

from alembic import op

revision: str = "018_backfill_skill_completeness"
down_revision: str | None = "017_add_skill_license"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 与 is_skill_complete 一致：risk_score、category 非空且 license 未判不合规。
_COMPLETE_EXPR = (
    "risk_score IS NOT NULL AND category IS NOT NULL AND category <> '' "
    "AND license_compliant IS DISTINCT FROM 0"
)

# 可见口径：字段完备且未软删除（skills 表上的 s 为别名）。
_VISIBLE_EXPR = "s.is_complete AND NOT s.is_soft_deleted"


def upgrade() -> None:
    # 1) 只写与目标值不一致的行，幂等且避免无谓整表重写。
    op.execute(
        "UPDATE skills SET is_complete = "
        f"({_COMPLETE_EXPR}) "
        f"WHERE is_complete IS DISTINCT FROM ({_COMPLETE_EXPR})"
    )

    # 2) 贡献者：SET 用关联子查询而非 JOIN 聚合，名下没有可见 skill 的贡献者
    #    （出现在聚合结果之外）也会被归零；表行数很小，整表重算成本可忽略。
    op.execute(
        "UPDATE contributors c SET skill_count = ("
        "  SELECT COUNT(*) FROM skills s"
        "  WHERE s.source = c.source AND s.author = c.author"
        f"    AND {_VISIBLE_EXPR}"
        ")"
    )

    # 3) 仓库：同口径按 skill_repo_id 聚合，skill_num 与扫描写入的
    #    unique_skill_count 保持一致。
    op.execute(
        "UPDATE skill_repos r SET skill_num = ("
        "  SELECT COUNT(*) FROM skills s"
        "  WHERE s.skill_repo_id = r.id"
        f"    AND {_VISIBLE_EXPR}"
        ")"
    )


def downgrade() -> None:
    # 纯数据回填（从字段推导统计值），不回滚：旧值本身就是需要修正的漂移，
    # 回退到错误统计没有意义；需要时可重新执行 upgrade 得到同一结果。
    pass

"""skills 子系统的数据契约（DTO）。

从 ``skill_manager.py`` 拆出：``SkillRepositoryRequest`` 是 CLI、discover 调度器、
请求构建器与 ``SkillManager`` 共同使用的入参模型，不应让调用方为了拿到这个
DTO 而 import 整个编排模块（``skill_manager`` 会连带拉起 git/扫描/安全检测等
重依赖）。
"""

from __future__ import annotations

from pydantic import BaseModel


class SkillRepositoryRequest(BaseModel):
    branch: str | None = None
    url: str | None = None
    platform: str | None = None
    sig_name: str | None = None
    # URL 方式贡献的单 Skill 收窄扫描（skills[].skill_url）：非空时只收录
    # 这些 SKILL.md 相对路径；None 表示整仓扫描
    skill_paths: list[str] | None = None
    # 原文件方式贡献（local_skills）：相对路径 → author / platform 两个平行映射，
    # 用于同一仓库（openEuler-skills catalog）内多个作者各自的 Skill 归属覆盖。
    skill_authors: dict[str, str] | None = None
    skill_platforms: dict[str, str] | None = None

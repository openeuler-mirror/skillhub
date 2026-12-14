from types import SimpleNamespace

import pytest

from src.skills.skill_id import (
    build_skill_id,
    extract_owner_repo,
    resolve_relative_skill_path,
    slugify_identifier,
)


class TestBuildSkillId:
    def test_root_skill_uses_repository_name(self):
        assert build_skill_id("github", "owner/repo", "SKILL.md") == "github:owner/repo/repo"

    def test_nested_skill_uses_parent_directory(self):
        assert (
            build_skill_id("github", "owner/repo", "skills/pdf-tools/SKILL.md")
            == "github:owner/repo/pdf-tools"
        )

    def test_non_skill_md_path_is_rejected(self):
        with pytest.raises(ValueError):
            build_skill_id("github", "owner/repo", "README.md")


class TestExtractOwnerRepo:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://github.com/owner/repo", "owner/repo"),
            ("https://github.com/owner/repo.git", "owner/repo"),
            ("https://atomgit.com/Owner Name/Repo_Name.git", "owner-name/repo_name"),
            ("git@github.com:owner/repo.git", "owner/repo"),
            ("  https://gitcode.com/owner/repo  ", "owner/repo"),
        ],
    )
    def test_supported_url_forms(self, url, expected):
        assert extract_owner_repo(url) == expected

    @pytest.mark.parametrize("url", [None, "", "https://github.com/only-repo"])
    def test_invalid_url_raises_value_error(self, url):
        with pytest.raises(ValueError):
            extract_owner_repo(url)


class TestSlugifyIdentifier:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("  Foo-Bar  ", "foo-bar"),
            ("Hello World!!", "hello-world"),
            ("Repo_Name.git", "repo_name.git"),
            ("---trim---", "trim"),
            ("中文技能", ""),
            ("   ", ""),
        ],
    )
    def test_normalization(self, value, expected):
        assert slugify_identifier(value) == expected


def _repo(url="https://github.com/owner/repo", source="github", branch=None):
    return SimpleNamespace(url=url, source=source, branch=branch)


def _record(skill_id="github:owner/repo/skill", source_url="", commit_id=None, version=None):
    return SimpleNamespace(
        skill_id=skill_id,
        source_url=source_url,
        commit_id=commit_id,
        version=version,
    )


class TestResolveRelativeSkillPath:
    def test_commit_id_marker_is_preferred(self):
        record = _record(
            source_url="https://github.com/owner/repo/blob/abc123/skills/pdf-tools/SKILL.md",
            commit_id="abc123",
        )

        assert resolve_relative_skill_path(_repo(), record) == "skills/pdf-tools/SKILL.md"

    def test_version_without_v_prefix_matches_tag_url(self):
        record = _record(
            source_url="https://github.com/owner/repo/blob/v0.0.3/skills/deploy/SKILL.md",
            version="0.0.3",
        )

        assert resolve_relative_skill_path(_repo(), record) == "skills/deploy/SKILL.md"

    def test_root_skill_url_returns_root_skill_md(self):
        record = _record(
            source_url="https://github.com/owner/repo/blob/main/SKILL.md",
            commit_id="main",
        )

        assert resolve_relative_skill_path(_repo(), record) == "SKILL.md"

    def test_unknown_ref_falls_back_to_generic_blob_regex(self):
        record = _record(
            source_url="https://github.com/owner/repo/blob/release-9.9/skills/audit/SKILL.md"
        )

        assert resolve_relative_skill_path(_repo(), record) == "skills/audit/SKILL.md"

    def test_non_skill_blob_path_falls_through_to_skill_id(self):
        record = _record(source_url="https://github.com/owner/repo/blob/main/README.md")

        assert resolve_relative_skill_path(_repo(), record) == "skill/SKILL.md"

    def test_skill_id_fallback_returns_nested_skill_md(self):
        assert resolve_relative_skill_path(_repo(), _record()) == "skill/SKILL.md"

    def test_skill_id_matching_repository_name_returns_root_skill_md(self):
        record = _record(skill_id="github:owner/repo/repo")

        assert resolve_relative_skill_path(_repo(), record) == "SKILL.md"

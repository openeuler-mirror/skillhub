from src.utils.skill_path import derive_skill_path


def test_blob_url_returns_skill_directory():
    url = "https://github.com/owner/repo/blob/main/skills/pdf-tools/SKILL.md"

    assert derive_skill_path(url, "github", None) == "skills/pdf-tools"


def test_blob_url_at_repo_root_means_repository_root():
    url = "https://github.com/owner/repo/blob/main/SKILL.md"

    assert derive_skill_path(url, "github", None) == ""


def test_gitlab_style_blob_url_is_supported():
    url = "https://gitlab.com/owner/repo/-/blob/v1.0.0/skills/deploy/SKILL.md"

    assert derive_skill_path(url, "gitlab", None) == "skills/deploy"


def test_blob_url_takes_precedence_over_skill_id():
    url = "https://github.com/owner/repo/blob/main/skills/from-url/SKILL.md"
    skill_id = "github:owner/repo/from-id"

    assert derive_skill_path(url, "github", skill_id) == "skills/from-url"


def test_skill_id_fallback_derives_nested_path():
    assert (
        derive_skill_path(None, "github", "github:owner/repo/skill-name", "https://github.com/owner/repo")
        == "skill-name"
    )


def test_skill_id_fallback_accepts_legacy_slash_format():
    assert (
        derive_skill_path(None, "github", "github/owner/repo/skill-name", "https://github.com/owner/repo")
        == "skill-name"
    )


def test_skill_id_equal_to_repo_prefix_means_repository_root():
    assert derive_skill_path(None, "github", "github:owner/repo", "https://github.com/owner/repo") == ""


def test_skill_id_matching_repository_name_means_root_skill():
    assert derive_skill_path(None, "github", "github:owner/repo/repo", "https://github.com/owner/repo") == ""


def test_unrelated_skill_id_returns_repository_root():
    assert derive_skill_path(None, "github", "atomgit:other/repo/skill", "https://github.com/owner/repo") == ""


def test_missing_repo_url_returns_empty_path():
    assert derive_skill_path(None, "github", "github:owner/repo/skill") == ""

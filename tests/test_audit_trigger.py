"""安全审计触发（skillspector）测试。"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.security.audit_trigger import trigger_existing_skill_audit
from src.security.detector import SecurityReport


def _detector(**overrides):
    async def trigger(url, version=None, skill_path=""):
        return 42

    async def detect(url, version=None, skill_path=""):
        return SecurityReport(
            resource_type="skill",
            resource_id=url,
            risk_level="high",
            risk_signals=[],
            details={"skillspector_score": 65},
        )

    values = {
        "has_skillspector": True,
        "trigger_skillspector": trigger,
        "detect_skillspector": detect,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _git_ops(materialized: bool = True, calls: list | None = None):
    def materialize(local_path, commit_id, skill_path):
        if calls is not None:
            calls.append((local_path, commit_id, skill_path))
        return materialized

    return SimpleNamespace(materialize_skill_objects=materialize)


def _repo(local_path="/cache/repo", url="https://github.com/o/r.git"):
    return SimpleNamespace(local_path=local_path, url=url)


async def _trigger(detector=None, git_ops=None, security_async_mode=False,
                   repo=None, relative_path="skills/a/SKILL.md",
                   commit_id="abc123", skill_id="sid-1"):
    return await trigger_existing_skill_audit(
        git_ops=git_ops if git_ops is not None else _git_ops(),
        security_detector=detector if detector is not None else _detector(),
        security_async_mode=security_async_mode,
        repo=repo if repo is not None else _repo(),
        relative_path=relative_path,
        commit_id=commit_id,
        skill_id=skill_id,
    )


class TestTriggerExistingSkillAudit:
    @pytest.mark.asyncio
    async def test_returns_none_without_detector(self):
        assert (
            await trigger_existing_skill_audit(
                git_ops=_git_ops(),
                security_detector=None,
                security_async_mode=False,
                repo=_repo(),
                relative_path="a/SKILL.md",
                commit_id="c",
                skill_id="s",
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_returns_none_when_skillspector_disabled(self):
        detector = _detector(has_skillspector=False)
        assert await _trigger(detector=detector) is None

    @pytest.mark.asyncio
    async def test_materialize_failure_returns_unknown_report(self):
        report = await _trigger(git_ops=_git_ops(materialized=False))
        assert isinstance(report, SecurityReport)
        assert report.risk_level == "unknown"
        assert report.details["error"] == "materialize_failed"

    @pytest.mark.asyncio
    async def test_materializes_skill_directory_before_triggering(self):
        calls: list = []
        await _trigger(git_ops=_git_ops(calls=calls))
        assert calls == [(Path("/cache/repo"), "abc123", "skills/a")]

    @pytest.mark.asyncio
    async def test_root_level_skill_uses_empty_path(self):
        calls: list = []
        await _trigger(git_ops=_git_ops(calls=calls), relative_path="SKILL.md")
        assert calls[-1][2] == ""

    @pytest.mark.asyncio
    async def test_skips_materialize_without_local_path_or_commit(self):
        calls: list = []
        await _trigger(git_ops=_git_ops(calls=calls), repo=_repo(local_path=""))
        await _trigger(git_ops=_git_ops(calls=calls), commit_id=None)
        assert calls == []

    @pytest.mark.asyncio
    async def test_async_mode_only_triggers_build(self):
        report = await _trigger(security_async_mode=True)
        assert report.details["skillspector_async"] is True
        assert report.details["skillspector_build_number"] == 42
        assert report.risk_level == "unknown"

    @pytest.mark.asyncio
    async def test_sync_mode_returns_detector_report(self):
        report = await _trigger(security_async_mode=False)
        assert report.risk_level == "high"
        assert report.details["skillspector_score"] == 65

    @pytest.mark.asyncio
    async def test_sync_failure_degrades_to_unknown(self):
        async def detect(url, version=None, skill_path=""):
            raise RuntimeError("jenkins down")

        report = await _trigger(detector=_detector(detect_skillspector=detect))
        assert report.risk_level == "unknown"
        assert report.details == {"error": "audit_failed", "source": "skillspector"}

    @pytest.mark.asyncio
    async def test_async_failure_marks_attempt_started(self):
        async def trigger(url, version=None, skill_path=""):
            raise RuntimeError("jenkins down")

        report = await _trigger(
            detector=_detector(trigger_skillspector=trigger),
            security_async_mode=True,
        )
        assert report.details["error"] == "audit_failed"
        assert report.details["skillspector_async"] is True
        assert report.details["skillspector_build_number"] is None

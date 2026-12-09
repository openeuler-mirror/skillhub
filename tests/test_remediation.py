"""统一补齐编排（src/jobs/remediation/__init__.py）与安全补跑
（src/jobs/remediation/security.py）的测试。"""

import re
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.jobs.remediation import security as security_backfill
from src.jobs.remediation.security import (
    LockBusyError,
    SecurityBackfillStats,
    _UnscoredRow,
    backfill_missing_security_audits,
)
from src.jobs import remediation
from src.jobs.remediation import run_remediations


class AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, traceback):
        return False


def lock_session_with(locked: bool) -> AsyncMock:
    session = AsyncMock()
    result = MagicMock()
    result.scalar.return_value = locked
    session.execute.return_value = result
    return session


def row(table: str = "skills") -> _UnscoredRow:
    return _UnscoredRow(
        table=table,
        id=uuid.uuid4(),
        skill_id="github/acme/agent-skills/example",
        source_url="https://github.com/acme/agent-skills/blob/main/SKILL.md",
        version=None,
        commit_id=None,
        repo_url="https://github.com/acme/agent-skills",
        repo_branch=None,
        repo_source="github",
        repo_local_path=None,
    )


class TestRunRemediations:
    async def test_runs_all_tasks_in_order(self):
        """orphan_cleanup → security → category → embedding 固定顺序执行。"""
        order: list[str] = []

        def make_runner(name, stats):
            async def runner():
                order.append(name)
                return stats

            return runner

        with (
            patch.object(remediation, "_run_orphan_cleanup", make_runner("orphan_cleanup", {"orphan_skills_deleted": 0, "dangling_audits_deleted": 0})),
            patch.object(remediation, "_run_security", make_runner("security", {"a": 1})),
            patch.object(remediation, "_run_category", make_runner("category", {"b": 2})),
            patch.object(remediation, "_run_embedding", make_runner("embedding", {"c": 3})),
        ):
            results = await run_remediations()

        assert order == ["orphan_cleanup", "security", "category", "embedding"]
        assert results["orphan_cleanup"]["orphan_skills_deleted"] == 0
        assert results["orphan_cleanup"]["dangling_audits_deleted"] == 0
        assert results["security"]["a"] == 1
        assert results["category"]["b"] == 2
        assert results["embedding"]["c"] == 3
        for name in order:
            assert re.fullmatch(r"\d{2}:\d{2}:\d{2}", results[name]["duration"]), name

    async def test_task_failure_is_isolated(self):
        """单任务异常记入该任务统计，不影响后续任务执行。"""

        async def broken():
            raise RuntimeError("boom")

        async def ok():
            return {"filled": 1}

        with (
            patch.object(remediation, "_run_orphan_cleanup", ok),
            patch.object(remediation, "_run_security", broken),
            patch.object(remediation, "_run_category", ok),
            patch.object(remediation, "_run_embedding", ok),
        ):
            results = await run_remediations()

        assert results["security"]["error"] == "remediation task failed"
        assert results["orphan_cleanup"]["filled"] == 1
        assert results["category"]["filled"] == 1
        assert results["embedding"]["filled"] == 1
        for name in ["orphan_cleanup", "security", "category", "embedding"]:
            assert re.fullmatch(r"\d{2}:\d{2}:\d{2}", results[name]["duration"]), name


class TestRunRemediationAndSave:
    async def test_saves_remediation_result_file(self, tmp_path):
        """补齐结果单独落盘 remediation-<ts>.json，各任务字段带 <key>_note。"""
        import json as json_lib

        result = {
            "security": {"total": 2, "triggered": 2, "failed": 0, "skipped": None, "duration": "00:00:05"},
            "category": {"total": 0, "filled": 0, "unclassified": 0, "failed": 0, "skipped": None},
            "embedding": {
                "total": 1,
                "indexed": 1,
                "failed_batches": 0,
                "failed_rows": 0,
                "skipped_empty": 0,
                "stale_skipped": 0,
            },
        }
        with patch.object(remediation, "run_remediations", AsyncMock(return_value=result)):
            saved = await remediation.run_remediation_and_save(result_dir=str(tmp_path))

        assert saved == result
        files = list(tmp_path.rglob("remediation-*.json"))
        assert len(files) == 1
        document = json_lib.loads(files[0].read_text(encoding="utf-8"))

        security = document["remediation_run"]["security"]
        assert security["triggered"] == 2
        assert security["triggered_note"] == "本轮成功重新触发 Jenkins 检测的行数"
        assert security["duration"] == "00:00:05"
        assert security["duration_note"] == "本任务耗时"
        assert document["remediation_run"]["category"]["filled_note"] == "本轮成功写入分类的行数"
        assert document["remediation_run"]["embedding"]["indexed_note"] == "本轮成功写入 embedding 的行数"
        assert "started_at" in document
        assert "finished_at" in document


class TestRemediationScheduler:
    async def test_skips_round_when_past_worker_end_time(self, monkeypatch):
        """worker.end_time 只约束定时轮：首轮补跑不受截止，第二轮到点后跳过。"""
        import asyncio
        from datetime import datetime
        from types import SimpleNamespace

        from src.jobs.remediation_scheduler import RemediationScheduler

        round_done = asyncio.Event()
        scheduler = RemediationScheduler(
            round_done,
            worker=SimpleNamespace(
                start_time="00:00", end_time="08:00", timezone="Asia/Shanghai"
            ),
        )
        run = AsyncMock()
        monkeypatch.setattr(
            "src.jobs.remediation_scheduler.run_remediation_and_save", run
        )
        monkeypatch.setattr(
            "src.jobs.remediation_scheduler.now_in",
            lambda tz: datetime(2026, 1, 1, 9, 0),
        )
        round_done.set()
        await scheduler.start()
        # 启动首轮是补跑，不受 end_time 截止：即使已过 08:00 也必须执行
        for _ in range(10):
            if run.await_count >= 1:
                break
            await asyncio.sleep(0)
        assert run.await_count == 1

        # 第二轮（定时轮）已过 end_time：跳过执行，但 round_done 仍置位
        round_done.set()
        for _ in range(5):
            await asyncio.sleep(0)
        assert run.await_count == 1
        assert scheduler.round_done.is_set() is True
        await scheduler.stop()

    async def test_triggers_remediation_after_round_done(self):
        """discover 每轮结束（round_done set）触发一次补齐，并 clear 信号防重入。"""
        import asyncio

        from src.jobs.remediation_scheduler import RemediationScheduler

        round_done = asyncio.Event()
        scheduler = RemediationScheduler(round_done)
        run_remediation = AsyncMock(return_value={"security": {"total": 0}})

        with patch(
            "src.jobs.remediation_scheduler.run_remediation_and_save",
            run_remediation,
        ):
            await scheduler.start()
            round_done.set()
            # 等后台任务消费信号并执行一轮（信号已 set，wait 立即返回）
            for _ in range(10):
                if run_remediation.await_count >= 1:
                    break
                await asyncio.sleep(0)
            await scheduler.stop()

        run_remediation.assert_awaited_once()
        # 消费后 clear，避免同一信号重复触发
        assert round_done.is_set() is False
        # 每轮补齐结束置位 round_done，供 license 全量重判 / LLM 复核等待
        assert scheduler.round_done.is_set() is True

    async def test_stop_sets_round_done_without_round(self):
        """即使未触发任何补齐轮，stop 也置位 round_done，避免等待方挂起。"""
        import asyncio

        from src.jobs.remediation_scheduler import RemediationScheduler

        round_done = asyncio.Event()
        scheduler = RemediationScheduler(round_done)
        await scheduler.start()
        assert scheduler.round_done.is_set() is False
        await scheduler.stop()
        assert scheduler.round_done.is_set() is True


class TestSecurityBackfill:
    async def test_raises_lock_busy_and_does_not_unlock(self, monkeypatch):
        lock_session = lock_session_with(False)
        monkeypatch.setattr(
            security_backfill,
            "AsyncSessionLocal",
            lambda: AsyncContext(lock_session),
        )

        with pytest.raises(LockBusyError):
            await backfill_missing_security_audits()

        # 只有 try_lock 一次，未持有锁就不解锁
        assert lock_session.execute.await_count == 1

    async def test_skips_when_audit_disabled(self):
        """安全检测关闭时直接跳过，不触达数据库。"""
        settings = MagicMock()
        settings.security.enable_audit = False
        with patch.object(security_backfill, "get_settings", return_value=settings):
            stats = await backfill_missing_security_audits()

        assert stats.skipped == "security audit disabled"
        assert stats.total == 0

    async def test_skips_when_skillspector_unavailable(self, monkeypatch):
        lock_session = lock_session_with(True)
        monkeypatch.setattr(
            security_backfill,
            "AsyncSessionLocal",
            lambda: AsyncContext(lock_session),
        )
        settings = MagicMock()
        settings.security.enable_audit = True

        with (
            patch.object(security_backfill, "get_settings", return_value=settings),
            patch.object(security_backfill, "_build_security_tools", return_value=(None, None)),
        ):
            stats = await backfill_missing_security_audits()

        assert stats.skipped == "skillspector unavailable"

    async def test_covers_both_record_tables(self, monkeypatch):
        """latest Skill 与 Tag 版本两张表都扫；游标逐批推进到空批次。"""
        lock_session = lock_session_with(True)
        monkeypatch.setattr(
            security_backfill,
            "AsyncSessionLocal",
            lambda: AsyncContext(lock_session),
        )
        settings = MagicMock()
        settings.security.enable_audit = True

        skills_rows = [row("skills")]
        versions_rows = [row("skill_versions")]

        async def fetch(table, after_id, limit):
            if table == "skills":
                return skills_rows if after_id is None else []
            return versions_rows if after_id is None else []

        write_mock = AsyncMock(return_value=1)
        with (
            patch.object(security_backfill, "get_settings", return_value=settings),
            patch.object(
                security_backfill, "_build_security_tools", return_value=(MagicMock(), MagicMock())
            ),
            patch.object(security_backfill, "_fetch_gap_chunk", AsyncMock(side_effect=fetch)),
            patch.object(security_backfill, "_trigger_chunk", AsyncMock(side_effect=lambda rows, *args: [(r, {"skillspector_build_number": 1}) for r in rows])),
            patch.object(security_backfill, "_write_chunk", write_mock),
        ):
            stats = await backfill_missing_security_audits(chunk_size=1)

        assert stats == SecurityBackfillStats(total=2, triggered=2, failed=0)
        assert write_mock.await_count == 2
        # 锁 + 解锁各一次
        assert lock_session.execute.await_count == 2

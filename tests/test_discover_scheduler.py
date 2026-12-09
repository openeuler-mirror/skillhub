"""DiscoverScheduler 单元测试：时间计算、配置接入与调度循环。"""

import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.jobs.discover_scheduler import DiscoverScheduler
from src.core.config import DiscoverSchedulerConfig
from src.core.scheduling import next_daily, window_deadline


class TestWindowDeadline:
    def test_same_day_window(self):
        now = datetime(2026, 8, 28, 1, 30)
        assert window_deadline(now, (0, 0), (8, 0)) == datetime(2026, 8, 28, 8, 0)

    def test_past_end_returns_past_deadline(self):
        now = datetime(2026, 8, 28, 9, 0)
        assert window_deadline(now, (0, 0), (8, 0)) == datetime(2026, 8, 28, 8, 0)

    def test_cross_midnight_uses_next_day_end(self):
        # 22:00 启动，截止 08:00 取次日
        now = datetime(2026, 8, 28, 22, 30)
        assert window_deadline(now, (22, 0), (8, 0)) == datetime(2026, 8, 29, 8, 0)

    def test_cross_midnight_early_morning_uses_today_end(self):
        # 凌晨复用前一晚窗口，截止为当天 08:00
        now = datetime(2026, 8, 29, 1, 0)
        assert window_deadline(now, (22, 0), (8, 0)) == datetime(2026, 8, 29, 8, 0)


class TestNextDaily:
    def test_before_trigger_time_today(self):
        now = datetime(2026, 8, 28, 1, 30)
        nxt = next_daily(now, (3, 0))
        assert nxt == datetime(2026, 8, 28, 3, 0)

    def test_after_trigger_time_rolls_to_tomorrow(self):
        now = datetime(2026, 8, 28, 4, 0)
        nxt = next_daily(now, (3, 0))
        assert nxt == datetime(2026, 8, 29, 3, 0)

    def test_at_exact_trigger_time_rolls_to_tomorrow(self):
        now = datetime(2026, 8, 28, 3, 0, 0, 1)
        nxt = next_daily(now, (3, 0))
        assert nxt == datetime(2026, 8, 29, 3, 0)


class TestConfigIntegration:
    def test_settings_has_worker_discover_defaults(self):
        from src.core.config import Settings

        settings = Settings()
        assert settings.worker.discover.enabled is True
        assert settings.worker.start_time == "00:00"
        assert settings.worker.timezone == "Asia/Shanghai"

    def test_config_yaml_section_parsed(self):
        # 验证 from_yaml 的解析路径；不绑定 config.yaml 的具体取值
        # （调度时刻等运维随时可改，断言具体值会随配置漂移误报）
        import re

        from src.core.config import Settings

        settings = Settings.from_yaml("config.yaml")
        assert isinstance(settings.worker.discover.enabled, bool)
        assert re.fullmatch(r"\d{2}:\d{2}", settings.worker.start_time)
        assert settings.worker.timezone


def _fake_result(**flags):
    return SimpleNamespace(skill_num=2, url="https://atomgit.com/a/b", **flags)


class TestRunDiscoverOnce:
    @pytest.fixture(autouse=True)
    def mock_catalog_sync(self, monkeypatch, tmp_path):
        """单轮 discover 测试使用临时 catalog，不执行真实 Git 同步。"""
        monkeypatch.setattr(
            "src.jobs.discover_scheduler.sync_openEuler_skills_repo",
            lambda: tmp_path,
        )

    @pytest.fixture
    def requests(self):
        return (
            [
                SimpleNamespace(url="https://atomgit.com/a/b"),
                SimpleNamespace(url="https://atomgit.com/c/d"),
                SimpleNamespace(url="https://atomgit.com/e/f"),
            ],
            ["community"],
        )

    async def test_classifies_each_repo_and_logs_summary(self, requests, caplog, tmp_path):
        scheduler = DiscoverScheduler(
            DiscoverSchedulerConfig(enabled=True),
            asyncio.Event(),
            worker=SimpleNamespace(
                start_time="00:00",
                result_dir=str(tmp_path),
                end_time="08:00",
                timezone="Asia/Shanghai",
            ),
        )
        caplog.set_level(logging.INFO, logger="src.jobs.discover_scheduler")

        results = [
            _fake_result(_created_new=True),
            _fake_result(_unchanged=True),
            _fake_result(_removed_existing=True),
        ]

        with (
            patch(
                "src.jobs.discover_scheduler.build_configured_discover_requests",
                return_value=requests,
            ),
            patch(
                "src.jobs.discover_scheduler.AsyncSessionLocal"
            ) as session_factory,
        ):
            session_ctx = AsyncMock()
            session_factory.return_value = session_ctx
            manager = SimpleNamespace(
                discover_configured_skill_repository=AsyncMock(side_effect=results),
                close=AsyncMock(),
            )
            with patch(
                "src.jobs.discover_scheduler.SkillManager", return_value=manager
            ):
                counters = await scheduler.run_discover_once()

        assert counters == {
            "created": 1,
            "rediscovered": 0,
            "unchanged": 1,
            "removed": 1,
            "no_skill": 0,
            "failed": 0,
        }

        # 每轮开始/结束日志与每仓耗时日志均已输出
        assert "round started" in caplog.text
        assert "round finished" in caplog.text
        assert "total" in caplog.text
        assert "avg" in caplog.text
        assert "slowest" in caplog.text
        assert caplog.text.count("took") == 3

    async def test_result_file_saved_with_details(self, requests, tmp_path):
        """每轮结果写入 JSON 文件，包含汇总统计与每仓明细。"""
        import json as json_lib

        scheduler = DiscoverScheduler(
            DiscoverSchedulerConfig(enabled=True),
            asyncio.Event(),
            worker=SimpleNamespace(
                start_time="00:00",
                result_dir=str(tmp_path),
                end_time="08:00",
                timezone="Asia/Shanghai",
            ),
        )
        results = [
            _fake_result(_created_new=True),
            _fake_result(_unchanged=True),
            _fake_result(_removed_existing=True),
        ]

        with (
            patch(
                "src.jobs.discover_scheduler.build_configured_discover_requests",
                return_value=requests,
            ),
            patch(
                "src.jobs.discover_scheduler.AsyncSessionLocal"
            ) as session_factory,
        ):
            session_factory.return_value = AsyncMock()
            manager = SimpleNamespace(
                discover_configured_skill_repository=AsyncMock(side_effect=results),
                close=AsyncMock(),
            )
            with patch(
                "src.jobs.discover_scheduler.SkillManager", return_value=manager
            ):
                await scheduler.run_discover_once()

        files = list(tmp_path.rglob("discover-*.json"))
        assert len(files) == 1
        document = json_lib.loads(files[0].read_text(encoding="utf-8"))

        assert document["total_repos"] == 3
        assert document["counters"] == {
            "created": 1,
            "created_note": "新建仓库记录并完成扫描",
            "rediscovered": 0,
            "rediscovered_note": "已有仓库 commit 变化并完成重扫",
            "unchanged": 1,
            "unchanged_note": "HEAD commit 与数据库相同，跳过扫描",
            "removed": 1,
            "removed_note": "已有仓库不再包含可扫描 Skill，删除 DB 仓库记录",
            "no_skill": 0,
            "no_skill_note": "新仓库没有可扫描 Skill，不创建 DB 仓库记录",
            "failed": 0,
            "failed_note": "当前仓库处理失败（clone/fetch 或扫描异常），详见 repos[].error",
        }
        assert document["config_keys"] == ["community"]
        # 各区块每项为 <key> + <key>_note（统计查询失败时 skill_stats 为 null）
        assert document["skill_stats"] is None
        assert "started_at" in document
        assert "finished_at" in document
        assert "total_seconds" in document
        assert "avg_seconds_per_repo" in document
        assert len(document["slowest_repos"]) == 3

        by_url = {repo["url"]: repo for repo in document["repos"]}
        assert len(by_url) == 3
        created = by_url["https://atomgit.com/a/b"]
        assert created["outcome"] == "created"
        assert created["skill_num"] == 2
        assert "duration_seconds" in created
        assert "error" not in created

    async def test_failed_repo_error_message_saved(self, requests, tmp_path):
        """失败仓库的异常信息写入结果文件。"""
        import json as json_lib

        scheduler = DiscoverScheduler(
            DiscoverSchedulerConfig(enabled=True),
            asyncio.Event(),
            worker=SimpleNamespace(
                start_time="00:00",
                result_dir=str(tmp_path),
                end_time="08:00",
                timezone="Asia/Shanghai",
            ),
        )
        with (
            patch(
                "src.jobs.discover_scheduler.build_configured_discover_requests",
                return_value=requests,
            ),
            patch(
                "src.jobs.discover_scheduler.AsyncSessionLocal"
            ) as session_factory,
        ):
            session_factory.return_value = AsyncMock()
            manager = SimpleNamespace(
                discover_configured_skill_repository=AsyncMock(
                    side_effect=[RuntimeError("clone timeout"), None, None]
                ),
                close=AsyncMock(),
            )
            with patch(
                "src.jobs.discover_scheduler.SkillManager", return_value=manager
            ):
                await scheduler.run_discover_once()

        document = json_lib.loads(
            next(tmp_path.rglob("discover-*.json")).read_text(encoding="utf-8")
        )
        failed = next(repo for repo in document["repos"] if repo["outcome"] == "failed")
        assert failed["error"] == "clone timeout"

    async def test_result_save_failure_does_not_break_run(self, requests, caplog):
        """结果文件写失败（目录不可写）不影响本轮执行与返回值。"""
        scheduler = DiscoverScheduler(
            DiscoverSchedulerConfig(enabled=True),
            asyncio.Event(),
            worker=SimpleNamespace(
                start_time="00:00",
                result_dir="/proc/forbidden-dir",
                end_time="08:00",
                timezone="Asia/Shanghai",
            ),
        )
        caplog.set_level(logging.WARNING, logger="src.jobs.discover_scheduler")

        with (
            patch(
                "src.jobs.discover_scheduler.build_configured_discover_requests",
                return_value=requests,
            ),
            patch(
                "src.jobs.discover_scheduler.AsyncSessionLocal"
            ) as session_factory,
        ):
            session_factory.return_value = AsyncMock()
            manager = SimpleNamespace(
                discover_configured_skill_repository=AsyncMock(
                    side_effect=[
                        _fake_result(_created_new=True),
                        _fake_result(_unchanged=True),
                        _fake_result(_removed_existing=True),
                    ]
                ),
                close=AsyncMock(),
            )
            with patch(
                "src.jobs.discover_scheduler.SkillManager", return_value=manager
            ):
                counters = await scheduler.run_discover_once()

        assert counters["created"] == 1
        assert "Failed to save discover result file" in caplog.text

    async def test_single_repo_failure_does_not_abort_run(self, requests, caplog, tmp_path):
        scheduler = DiscoverScheduler(
            DiscoverSchedulerConfig(enabled=True),
            asyncio.Event(),
            worker=SimpleNamespace(
                start_time="00:00",
                result_dir=str(tmp_path),
                end_time="08:00",
                timezone="Asia/Shanghai",
            ),
        )
        caplog.set_level(logging.INFO, logger="src.jobs.discover_scheduler")

        with (
            patch(
                "src.jobs.discover_scheduler.build_configured_discover_requests",
                return_value=requests,
            ),
            patch(
                "src.jobs.discover_scheduler.AsyncSessionLocal"
            ) as session_factory,
        ):
            session_factory.return_value = AsyncMock()
            manager = SimpleNamespace(
                discover_configured_skill_repository=AsyncMock(
                    side_effect=[_fake_result(_created_new=True), RuntimeError("boom"), None]
                ),
                close=AsyncMock(),
            )
            with patch(
                "src.jobs.discover_scheduler.SkillManager", return_value=manager
            ):
                counters = await scheduler.run_discover_once()

        assert counters["created"] == 1
        assert counters["failed"] == 1
        assert counters["no_skill"] == 1

        # 失败仓库的日志带耗时（after Xs）
        assert "[Discover] failed for" in caplog.text
        assert "after" in caplog.text


class TestSchedulerLoop:
    async def test_loop_runs_once_per_upstream_tick(self):
        """任务链每置位一次上游信号，discover 执行一轮并置位 round_done。"""
        upstream = asyncio.Event()
        scheduler = DiscoverScheduler(DiscoverSchedulerConfig(enabled=True), upstream)

        calls = []

        async def fake_run(sched):
            calls.append("run")
            if len(calls) == 2:
                sched._running = False

        with patch.object(DiscoverScheduler, "run_discover_once", fake_run):
            # 定时任务链触发器启动时立即置位一次
            upstream.set()
            scheduler._running = True
            task = asyncio.create_task(scheduler._loop())
            while not calls:
                await asyncio.sleep(0)
            # 触发信号在第一轮开始前已被消费
            assert upstream.is_set() is False
            upstream.set()
            while len(calls) < 2:
                await asyncio.sleep(0)
            await task

        assert calls == ["run", "run"]
        assert scheduler.round_done.is_set()

    async def test_loop_sets_round_done_when_scan_fails(self, caplog):
        """单轮扫描异常也必须置位每轮完成信号并记录错误。"""
        caplog.set_level(logging.ERROR, logger="src.jobs.discover_scheduler")
        upstream = asyncio.Event()
        upstream.set()
        scheduler = DiscoverScheduler(DiscoverSchedulerConfig(enabled=True), upstream)

        async def fake_run(sched):
            sched._running = False
            raise RuntimeError("scan failed")

        with patch.object(DiscoverScheduler, "run_discover_once", fake_run):
            scheduler._running = True
            await scheduler._loop()

        assert scheduler.round_done.is_set()
        assert "round failed" in caplog.text

    async def test_start_stop_lifecycle(self):
        config = DiscoverSchedulerConfig(enabled=True)
        scheduler = DiscoverScheduler(config, asyncio.Event())
        with patch.object(DiscoverScheduler, "run_discover_once", AsyncMock()):
            await scheduler.start()
            assert scheduler._running is True
            assert scheduler._task is not None
            await scheduler.stop()
        assert scheduler._running is False
        assert scheduler._task is None
        # 停止时也置位 round_done，避免下游任务被挂起
        assert scheduler.round_done.is_set()

    async def test_start_is_idempotent(self):
        config = DiscoverSchedulerConfig(enabled=True)
        scheduler = DiscoverScheduler(config, asyncio.Event())
        with patch.object(DiscoverScheduler, "run_discover_once", AsyncMock()):
            await scheduler.start()
            task = scheduler._task
            await scheduler.start()
            assert scheduler._task is task
            await scheduler.stop()


class TestStartDiscoverScheduler:
    async def test_returns_none_when_disabled(self):
        from src.jobs.discover_scheduler import start_discover_scheduler

        settings = SimpleNamespace(
            worker=SimpleNamespace(discover=DiscoverSchedulerConfig(enabled=False))
        )
        with patch("src.core.config.get_settings", return_value=settings):
            result = await start_discover_scheduler(asyncio.Event())
        assert result is None

    async def test_returns_none_without_upstream(self):
        from src.jobs.discover_scheduler import start_discover_scheduler

        settings = SimpleNamespace(
            worker=SimpleNamespace(
                discover=DiscoverSchedulerConfig(enabled=True),
                start_time="00:00",
                end_time="08:00",
                timezone="Asia/Shanghai",
                result_dir="",
                result_keep_days=30,
            )
        )
        with patch("src.core.config.get_settings", return_value=settings):
            result = await start_discover_scheduler(None)
        assert result is None

    async def test_starts_and_returns_scheduler_when_enabled(self):
        from src.jobs.discover_scheduler import start_discover_scheduler

        settings = SimpleNamespace(
            worker=SimpleNamespace(
                discover=DiscoverSchedulerConfig(enabled=True),
                start_time="00:00",
                end_time="08:00",
                timezone="Asia/Shanghai",
                result_dir="",
                result_keep_days=30,
            )
        )
        with patch("src.core.config.get_settings", return_value=settings):
            scheduler = await start_discover_scheduler(asyncio.Event())
        assert scheduler is not None
        await scheduler.stop()


class TestWorkerDeadline:
    async def test_skips_round_when_past_end_time(self, monkeypatch):
        """启动补跑轮不受 end_time 截止；定时轮到点后不再开始新一轮。"""
        upstream = asyncio.Event()
        scheduler = DiscoverScheduler(
            DiscoverSchedulerConfig(),
            upstream,
            worker=SimpleNamespace(
                start_time="00:00",
                end_time="08:00",
                timezone="Asia/Shanghai",
                result_dir="",
            ),
        )
        run = AsyncMock()
        monkeypatch.setattr(scheduler, "run_discover_once", run)
        monkeypatch.setattr(
            "src.jobs.discover_scheduler.now_in",
            lambda tz: datetime(2026, 1, 1, 9, 0),
        )
        upstream.set()
        await scheduler.start()
        for _ in range(5):
            await asyncio.sleep(0)
        # 启动补跑轮不受截止，应真正执行。
        assert run.await_count == 1
        assert scheduler.round_done.is_set() is True

        # 定时轮已过 end_time，应跳过。
        scheduler.round_done.clear()
        upstream.set()
        for _ in range(5):
            await asyncio.sleep(0)
        assert run.await_count == 1
        await scheduler.stop()


class TestSkillStatsWithNotes:
    def test_nested_sections_get_notes(self):
        """skill_stats 各层字段（含 security_audit / index_creation）均补 <key>_note。"""
        from src.skills.discover_result import skill_stats_with_notes

        raw = {
            "total_skills": 9008,
            "category_distribution": {"others": 12},
            "security_audit": {
                "audited": 8996,
                "pending": 0,
                "failed": 0,
                "failed_skills": [],
                "failed_skills_truncated": False,
            },
            "index_creation": {
                "total": 9008,
                "indexed": 9000,
                "missing": 0,
                "not_required": 8,
            },
        }
        merged = skill_stats_with_notes(raw)

        # category_distribution 是数据字典（{category: count}），不参与递归说明断言
        data_only_keys = {"category_distribution"}

        def assert_every_key_noted(node):
            for key, value in node.items():
                if key.endswith("_note") or key in data_only_keys:
                    continue
                if isinstance(value, dict):
                    assert node.get(f"{key}_note"), f"{key} 缺说明"
                    assert_every_key_noted(value)
                else:
                    assert node.get(f"{key}_note"), f"{key} 缺说明"

        assert_every_key_noted(merged)
        # 数值原样保留，说明挂在对应 <key>_note 上
        assert merged["total_skills"] == 9008
        assert merged["security_audit"]["audited"] == 8996
        assert merged["index_creation"]["not_required"] == 8
        assert merged["index_creation"]["not_required_note"].startswith("字段未完备或已下架且未建索引")

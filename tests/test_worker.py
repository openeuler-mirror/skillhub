"""worker 下游任务启动时序的回归测试。

覆盖：
1. LLM 审核调度器通过构造注入接收 remediation 调度器（上游首轮完成信号）；
2. LLM 审核启动失败被隔离，worker 仍能继续运行；
3. LLM 审核关闭时跳过启动；
4. discover 关闭（remediation 不启动）时，LLM 审核收到 None 上游；
5. license 全量重判调度器接收 remediation 调度器作为上游每轮完成信号来源，
   由 license_relicensing.enabled 开关控制（默认关闭）。

license 全量重判已从 remediation 拆出为独立调度器（每轮触发），本文件覆盖其
worker 侧启动接线。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import src.jobs.worker as worker


def _settings(
    *,
    discover_enabled: bool = True,
    audit_enabled: bool = True,
    license_enabled: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        security=SimpleNamespace(enable_audit=False),
        discover_scheduler=SimpleNamespace(enabled=discover_enabled),
        license_relicensing=SimpleNamespace(enabled=license_enabled),
        audit_llm_review=SimpleNamespace(enabled=audit_enabled),
    )


def _remediation() -> SimpleNamespace:
    return SimpleNamespace(
        first_round_done=asyncio.Event(),
        round_done=asyncio.Event(),
    )


async def test_audit_receives_remediation_scheduler_as_upstream():
    """LLM 审核调度器收到 remediation 调度器作为上游首轮完成信号来源。"""
    discover = SimpleNamespace()
    remediation = _remediation()
    received: dict[str, object] = {}

    async def start_discover():
        return discover

    async def start_remediation(_discover):
        return remediation

    async def start_audit(upstream):
        received["upstream"] = upstream
        return "audit-scheduler"

    with (
        patch.object(worker, "settings", _settings(license_enabled=False)),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_discover_scheduler", start_discover),
        patch.object(worker, "start_remediation_scheduler", start_remediation),
        patch.object(worker, "start_license_relicensing_scheduler", AsyncMock()) as start_license,
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)

    assert received["upstream"] is remediation
    assert result == (None, discover, remediation, None, "audit-scheduler")
    # 关闭 license_relicensing 时不启动 license 全量重判调度器
    start_license.assert_not_awaited()


async def test_audit_start_failure_is_isolated():
    """audit 启动异常被隔离，worker 仍返回已启动的调度器引用。"""
    discover = SimpleNamespace()
    remediation = _remediation()

    async def start_discover():
        return discover

    async def start_remediation(_discover):
        return remediation

    async def start_audit(upstream):
        raise RuntimeError("audit start boom")

    with (
        patch.object(worker, "settings", _settings()),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_discover_scheduler", start_discover),
        patch.object(worker, "start_remediation_scheduler", start_remediation),
        patch.object(worker, "start_license_relicensing_scheduler", AsyncMock(return_value=None)),
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)

    assert result == (None, discover, remediation, None, None)


async def test_audit_disabled_skips_audit():
    """audit 关闭时，不调用 audit 启动入口。"""
    discover = SimpleNamespace()
    remediation = _remediation()

    async def start_discover():
        return discover

    async def start_remediation(_discover):
        return remediation

    with (
        patch.object(
            worker,
            "settings",
            _settings(audit_enabled=False),
        ),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_discover_scheduler", start_discover),
        patch.object(worker, "start_remediation_scheduler", start_remediation),
        patch.object(worker, "start_license_relicensing_scheduler", AsyncMock(return_value=None)),
    ):
        result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)

    assert result == (None, discover, remediation, None, None)


async def test_audit_without_discover_gets_none_upstream():
    """discover 关闭（remediation 不启动）时，LLM 审核收到 None 上游。"""
    received: dict[str, object] = {}

    async def start_audit(upstream):
        received["upstream"] = upstream
        return "audit-scheduler"

    with (
        patch.object(worker, "settings", _settings(discover_enabled=False)),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_license_relicensing_scheduler", AsyncMock(return_value=None)),
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)

    assert received["upstream"] is None
    assert result == (None, None, None, None, "audit-scheduler")


async def test_license_relicensing_receives_remediation_scheduler_as_upstream():
    """license 全量重判调度器收到 remediation 调度器作为上游每轮完成信号来源。"""
    discover = SimpleNamespace()
    remediation = _remediation()
    received: dict[str, object] = {}

    async def start_discover():
        return discover

    async def start_remediation(_discover):
        return remediation

    async def start_license(upstream):
        received["upstream"] = upstream
        return "license-scheduler"

    async def start_audit(upstream):
        return "audit-scheduler"

    with (
        patch.object(worker, "settings", _settings(license_enabled=True)),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_discover_scheduler", start_discover),
        patch.object(worker, "start_remediation_scheduler", start_remediation),
        patch.object(worker, "start_license_relicensing_scheduler", start_license),
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)

    assert received["upstream"] is remediation
    assert result == (None, discover, remediation, "license-scheduler", "audit-scheduler")

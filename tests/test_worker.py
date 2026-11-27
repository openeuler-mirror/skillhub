"""worker 下游任务启动时序的回归测试。

覆盖：
1. LLM 审核调度器通过构造注入接收 remediation 调度器（上游首轮完成信号）；
2. LLM 审核启动失败被隔离，worker 仍能继续运行；
3. LLM 审核关闭时跳过启动；
4. discover 关闭（remediation 不启动）时，LLM 审核收到 None 上游。

license 定时任务已移除，本文件不再覆盖 license 调度器。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import src.jobs.worker as worker


def _settings(
    *,
    discover_enabled: bool = True,
    audit_enabled: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        security=SimpleNamespace(enable_audit=False),
        discover_scheduler=SimpleNamespace(enabled=discover_enabled),
        audit_llm_review=SimpleNamespace(enabled=audit_enabled),
    )


async def test_audit_receives_remediation_scheduler_as_upstream():
    """LLM 审核调度器收到 remediation 调度器作为上游首轮完成信号来源。"""
    discover = SimpleNamespace()
    remediation = SimpleNamespace(first_round_done=asyncio.Event())
    received: dict[str, object] = {}

    async def start_discover():
        return discover

    async def start_remediation(_discover):
        return remediation

    async def start_audit(upstream):
        received["upstream"] = upstream
        return "audit-scheduler"

    with (
        patch.object(worker, "settings", _settings()),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_discover_scheduler", start_discover),
        patch.object(worker, "start_remediation_scheduler", start_remediation),
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)

    assert received["upstream"] is remediation
    assert result == (None, discover, remediation, "audit-scheduler")


async def test_audit_start_failure_is_isolated():
    """audit 启动异常被隔离，worker 仍返回已启动的调度器引用。"""
    discover = SimpleNamespace()
    remediation = SimpleNamespace(first_round_done=asyncio.Event())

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
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)

    assert result == (None, discover, remediation, None)


async def test_audit_disabled_skips_audit():
    """audit 关闭时，不调用 audit 启动入口。"""
    discover = SimpleNamespace()
    remediation = SimpleNamespace(first_round_done=asyncio.Event())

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
    ):
        result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)

    assert result == (None, discover, remediation, None)


async def test_audit_without_discover_gets_none_upstream():
    """discover 关闭（remediation 不启动）时，LLM 审核收到 None 上游。"""
    received: dict[str, object] = {}

    async def start_audit(upstream):
        received["upstream"] = upstream
        return "audit-scheduler"

    with (
        patch.object(worker, "settings", _settings(discover_enabled=False)),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)

    assert received["upstream"] is None
    assert result == (None, None, None, "audit-scheduler")

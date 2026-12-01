"""worker 顺序任务链的回归测试。

覆盖：
1. 定时任务链：启动立即触发一轮，所有任务共用 discover 的触发时刻；
2. LLM 复核调度器接收链尾任务（license → remediation → discover → 触发器）
   的每轮完成事件；
3. LLM 复核启动失败被隔离，worker 仍能继续运行；
4. LLM 复核关闭时跳过启动；
5. discover 关闭时，下游任务直接消费定时任务链触发信号；
6. license 全量重判接收 remediation 每轮完成事件；remediation 关闭时回退
   discover 每轮完成事件；
7. remediation 开关关闭时跳过补齐，但仍启动 license / audit。

启动链把所有下游任务的「上游完成信号」统一成一个透传变量：任务关闭时信号
原样传下去，任务启动则换成它自己的完成信号。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import src.jobs.worker as worker


def _settings(
    *,
    discover_enabled: bool = True,
    remediation_enabled: bool = True,
    audit_enabled: bool = True,
    license_enabled: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        security=SimpleNamespace(enable_audit=False),
        worker=SimpleNamespace(
            start_time="00:00",
            end_time="08:00",
            timezone="Asia/Shanghai",
            discover=SimpleNamespace(enabled=discover_enabled),
            remediation=SimpleNamespace(enabled=remediation_enabled),
            license_relicensing=SimpleNamespace(enabled=license_enabled),
            audit_llm_review=SimpleNamespace(enabled=audit_enabled),
        ),
    )


def _remediation() -> SimpleNamespace:
    return SimpleNamespace(round_done=asyncio.Event())


def _discover() -> SimpleNamespace:
    return SimpleNamespace(round_done=asyncio.Event())


async def _run_background_tasks():
    """执行启动链并停掉触发器，避免后台任务残留到下一个用例。"""
    result = await asyncio.wait_for(worker._run_background_tasks(), timeout=1)
    await result[1].stop()
    return result


def test_scheduled_task_chain_trigger_rejects_invalid_start_time():
    with pytest.raises(ValueError):
        worker._ScheduledTaskChainTrigger(
            SimpleNamespace(start_time="25:00", timezone="Asia/Shanghai")
        )


async def test_scheduled_task_chain_trigger_ticks_immediately():
    """触发器启动即置位，服务重启后无需等当天触发点。"""
    trigger = worker._ScheduledTaskChainTrigger(
        SimpleNamespace(start_time="00:00", timezone="Asia/Shanghai")
    )
    await trigger.start()
    assert trigger.tick.is_set()
    await trigger.stop()


async def test_scheduled_task_chain_trigger_start_is_idempotent():
    trigger = worker._ScheduledTaskChainTrigger(
        SimpleNamespace(start_time="00:00", timezone="Asia/Shanghai")
    )
    await trigger.start()
    task = trigger._task
    await trigger.start()

    assert trigger._task is task
    await trigger.stop()


async def test_scheduled_task_chain_trigger_ticks_at_next_run():
    """每日等待结束后再次置位，驱动下一轮任务链。"""
    trigger = worker._ScheduledTaskChainTrigger(
        SimpleNamespace(start_time="00:00", timezone="Asia/Shanghai")
    )
    second_sleep_started = asyncio.Event()
    sleep_count = 0

    async def fake_sleep(_seconds):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count == 1:
            return
        second_sleep_started.set()
        await asyncio.Future()

    with patch.object(worker.asyncio, "sleep", fake_sleep):
        await trigger.start()
        trigger.tick.clear()
        await asyncio.wait_for(second_sleep_started.wait(), timeout=1)
        assert trigger.tick.is_set()
        await trigger.stop()


async def test_scheduled_task_chain_trigger_stop_does_not_tick():
    """停止只终止计时循环，不应启动额外一轮任务链。"""
    trigger = worker._ScheduledTaskChainTrigger(
        SimpleNamespace(start_time="00:00", timezone="Asia/Shanghai")
    )
    await trigger.start()
    trigger.tick.clear()
    await trigger.stop()

    assert trigger.tick.is_set() is False


async def test_audit_waits_remediation_round_done_when_license_disabled():
    """license 未启用时，LLM 复核回退到 remediation 每轮完成信号。"""
    discover = _discover()
    remediation = _remediation()
    received: dict[str, object] = {}

    async def start_discover(_upstream):
        return discover

    async def start_remediation(_upstream):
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
        result = await _run_background_tasks()

    assert received["upstream"] is remediation.round_done
    assert result[2:] == (discover, remediation, None, "audit-scheduler")
    # 关闭 license_relicensing 时不启动 license 全量重判调度器
    start_license.assert_not_awaited()


async def test_audit_start_failure_is_isolated():
    """audit 启动异常被隔离，worker 仍返回已启动的调度器引用。"""
    discover = _discover()
    remediation = _remediation()

    async def start_discover(_upstream):
        return discover

    async def start_remediation(_upstream):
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
        result = await _run_background_tasks()

    assert result[2:] == (discover, remediation, None, None)


async def test_audit_disabled_skips_audit():
    """audit 关闭时，不调用 audit 启动入口。"""
    discover = _discover()
    remediation = _remediation()

    async def start_discover(_upstream):
        return discover

    async def start_remediation(_upstream):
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
        result = await _run_background_tasks()

    assert result[2:] == (discover, remediation, None, None)


async def test_downstream_uses_chain_trigger_when_discover_disabled():
    """discover 关闭时，下游任务直接消费定时任务链触发信号。"""
    received: dict[str, object] = {}

    async def start_audit(upstream):
        received["upstream"] = upstream
        return "audit-scheduler"

    with (
        patch.object(
            worker,
            "settings",
            _settings(
                discover_enabled=False,
                remediation_enabled=False,
                license_enabled=False,
            ),
        ),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await _run_background_tasks()

    assert received["upstream"] is result[1].tick
    assert result[2:] == (None, None, None, "audit-scheduler")


async def test_remediation_uses_chain_trigger_when_discover_disabled():
    """discover 关闭时，第一个下游任务直接跟随定时任务链触发器。"""
    remediation = _remediation()
    received: dict[str, object] = {}

    async def start_remediation(upstream):
        received["upstream"] = upstream
        return remediation

    with (
        patch.object(
            worker,
            "settings",
            _settings(
                discover_enabled=False,
                license_enabled=False,
                audit_enabled=False,
            ),
        ),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_remediation_scheduler", start_remediation),
    ):
        result = await _run_background_tasks()

    assert received["upstream"] is result[1].tick
    assert result[2:] == (None, remediation, None, None)


async def test_license_scheduler_is_audit_upstream():
    """license 已启动时，LLM 复核等待 license 每轮完成信号。"""
    discover = _discover()
    remediation = _remediation()
    license_scheduler = SimpleNamespace(round_done=asyncio.Event())
    received: dict[str, object] = {}

    async def start_discover(_upstream):
        return discover

    async def start_remediation(upstream):
        received["remediation_upstream"] = upstream
        return remediation

    async def start_license(upstream):
        received["license_upstream"] = upstream
        return license_scheduler

    async def start_audit(upstream):
        received["audit_upstream"] = upstream
        return "audit-scheduler"

    with (
        patch.object(worker, "settings", _settings(license_enabled=True)),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_discover_scheduler", start_discover),
        patch.object(worker, "start_remediation_scheduler", start_remediation),
        patch.object(worker, "start_license_relicensing_scheduler", start_license),
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await _run_background_tasks()

    assert received["remediation_upstream"] is discover.round_done
    assert received["license_upstream"] is remediation.round_done
    assert received["audit_upstream"] is license_scheduler.round_done
    assert result[2:] == (
        discover,
        remediation,
        license_scheduler,
        "audit-scheduler",
    )


async def test_license_falls_back_to_discover_when_remediation_disabled():
    """remediation 关闭时，license 直接跟随 discover 每轮完成事件。"""
    discover = _discover()
    license_scheduler = SimpleNamespace(round_done=asyncio.Event())
    received: dict[str, object] = {}

    async def start_discover(_upstream):
        return discover

    async def start_license(upstream):
        received["license_upstream"] = upstream
        return license_scheduler

    async def start_audit(upstream):
        received["audit_upstream"] = upstream
        return "audit-scheduler"

    with (
        patch.object(worker, "settings", _settings(remediation_enabled=False)),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_discover_scheduler", start_discover),
        patch.object(worker, "start_remediation_scheduler", AsyncMock()) as start_remediation,
        patch.object(worker, "start_license_relicensing_scheduler", start_license),
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
    ):
        result = await _run_background_tasks()

    start_remediation.assert_not_awaited()
    assert received["license_upstream"] is discover.round_done
    assert received["audit_upstream"] is license_scheduler.round_done
    assert result[2:] == (discover, None, license_scheduler, "audit-scheduler")


async def test_audit_falls_back_to_discover_when_remediation_and_license_disabled():
    """remediation 与 license 都关闭时，LLM 复核等待 discover 每轮完成。"""
    discover = _discover()
    received: dict[str, object] = {}

    async def start_discover(_upstream):
        return discover

    async def start_audit(upstream):
        received["audit_upstream"] = upstream
        return "audit-scheduler"

    with (
        patch.object(
            worker,
            "settings",
            _settings(remediation_enabled=False, license_enabled=False),
        ),
        patch.object(worker, "run_migration", AsyncMock()),
        patch.object(worker, "start_discover_scheduler", start_discover),
        patch.object(worker, "start_audit_llm_review_scheduler", start_audit),
        patch.object(worker, "start_license_relicensing_scheduler", AsyncMock()) as start_license,
    ):
        result = await _run_background_tasks()

    start_license.assert_not_awaited()
    assert received["audit_upstream"] is discover.round_done
    assert result[2:] == (discover, None, None, "audit-scheduler")

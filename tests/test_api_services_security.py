"""安全审计服务（SecurityService）测试。"""

from types import SimpleNamespace

import pytest

from src.api.services.security import SecurityService
from src.security.detector import RiskSignal, SecurityReport


def _signal(severity: str = "HIGH") -> RiskSignal:
    return RiskSignal(
        id="rule-1",
        name="dangerous-call",
        description="calls os.system",
        severity=severity,
        data={"file": "a.py"},
    )


class _Repo:
    def __init__(self, skill=None):
        self._skill = skill
        self.upserts: list = []
        self.updates: list = []

    async def get_by_skill_id(self, skill_id):
        return self._skill

    async def upsert_by_resource(self, resource_type, resource_id, data):
        self.upserts.append((resource_type, resource_id, data))

    async def update(self, skill_id, values):
        self.updates.append((skill_id, values))


class _Session:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


def _service(detector, skill=None):
    service = SecurityService(session=_Session())
    service.skill_repo = _Repo(skill)
    service.audit_repo = service.skill_repo
    service.detector = detector
    return service


def _detector(**overrides):
    async def trigger(url, version=None, skill_path=""):
        return 7

    async def detect(url, version=None, skill_path=""):
        return SecurityReport(
            resource_type="skill",
            resource_id=url,
            risk_level="unknown",
            risk_signals=[],
            details={},
        )

    def calculate_risk_level(signals):
        return "low"

    values = {
        "has_skillspector": True,
        "trigger_skillspector": trigger,
        "detect_skillspector": detect,
        "_calculate_risk_level": calculate_risk_level,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _skill():
    return SimpleNamespace(id="skill-1", version="1.0.0", commit_id="abc")


class TestAuditSkill:
    @pytest.mark.asyncio
    async def test_missing_skill_returns_error(self):
        service = _service(_detector())
        assert await service.audit_skill("nope", "github", "url", {}) == {
            "error": "Skill not found"
        }

    @pytest.mark.asyncio
    async def test_no_scanner_configured_yields_unknown_risk(self):
        service = _service(_detector(has_skillspector=False), skill=_skill())
        result = await service.audit_skill("skill-1", "github", "url", {})
        assert result["risk_level"] == "unknown"
        assert result["risk_score"] is None
        assert result["scanners"] == []
        assert service.session.commits == 1
        assert service.audit_repo.upserts[0][2]["audit_type"] == "none"

    @pytest.mark.asyncio
    async def test_sync_scan_uses_report_level_and_score(self):
        async def detect(url, version=None, skill_path=""):
            return SecurityReport(
                resource_type="skill",
                resource_id=url,
                risk_level="high",
                risk_signals=[_signal()],
                details={"skillspector_score": 65},
            )

        service = _service(_detector(detect_skillspector=detect), skill=_skill())
        result = await service.audit_skill("skill-1", "github", "url", {})
        assert result["risk_level"] == "high"
        assert result["risk_score"] == 65
        assert result["scanners"] == ["skillspector"]
        assert result["risk_signals"][0]["id"] == "rule-1"
        assert service.audit_repo.updates[-1] == ("skill-1", {"risk_score": 65})

    @pytest.mark.asyncio
    async def test_sync_scan_without_score_maps_level_to_score(self):
        async def detect(url, version=None, skill_path=""):
            return SecurityReport(
                resource_type="skill",
                resource_id=url,
                risk_level="medium",
                risk_signals=[_signal("MEDIUM")],
                details={},
            )

        service = _service(_detector(detect_skillspector=detect), skill=_skill())
        result = await service.audit_skill("skill-1", "github", "url", {})
        assert result["risk_score"] == 35

    @pytest.mark.asyncio
    async def test_unknown_report_with_signals_uses_signal_level(self):
        async def detect(url, version=None, skill_path=""):
            return SecurityReport(
                resource_type="skill",
                resource_id=url,
                risk_level="unknown",
                risk_signals=[_signal("CRITICAL")],
                details={},
            )

        detector = _detector(
            detect_skillspector=detect,
            _calculate_risk_level=lambda signals: "critical",
        )
        service = _service(detector, skill=_skill())
        result = await service.audit_skill("skill-1", "github", "url", {})
        assert result["risk_level"] == "critical"
        assert result["risk_score"] == 90

    @pytest.mark.asyncio
    async def test_empty_report_is_not_counted_as_scanner(self):
        service = _service(_detector(), skill=_skill())
        result = await service.audit_skill("skill-1", "github", "url", {})
        assert result["scanners"] == []
        assert result["risk_level"] == "unknown"

    @pytest.mark.asyncio
    async def test_async_mode_only_triggers_build(self):
        service = _service(_detector(), skill=_skill())
        result = await service.audit_skill("skill-1", "github", "url", {}, async_mode=True)
        assert result["risk_level"] == "unknown"
        assert result["risk_score"] is None
        assert result["scanners"] == ["skillspector"]
        details = service.audit_repo.upserts[0][2]["details"]
        assert details["skillspector_build_number"] == 7
        assert details["skillspector_async"] is True

    @pytest.mark.asyncio
    async def test_explicit_scanners_skip_default_detection(self):
        service = _service(_detector(has_skillspector=False), skill=_skill())
        result = await service.audit_skill("skill-1", "github", "url", {}, scanners=[])
        assert result["scanners"] == []


class TestAuditExternal:
    @pytest.mark.asyncio
    async def test_async_mode_returns_build_number(self):
        service = _service(_detector())
        result = await service.audit_external("https://github.com/o/r", async_mode=True)
        assert result["risk_level"] == "unknown"
        assert result["details"]["skillspector_build_number"] == 7
        assert result["git_url"] == "https://github.com/o/r"

    @pytest.mark.asyncio
    async def test_sync_mode_returns_signals_with_data(self):
        async def detect(url, version=None, skill_path=""):
            return SecurityReport(
                resource_type="skill",
                resource_id=url,
                risk_level="low",
                risk_signals=[_signal()],
                details={"skillspector_score": 10},
            )

        service = _service(_detector(detect_skillspector=detect))
        result = await service.audit_external("https://github.com/o/r")
        assert result["risk_level"] == "low"
        assert result["risk_score"] == 10
        assert result["risk_signals"][0]["data"] == {"file": "a.py"}

    @pytest.mark.asyncio
    async def test_no_scanner_yields_unknown(self):
        service = _service(_detector(has_skillspector=False))
        result = await service.audit_external("https://github.com/o/r", scanners=[])
        assert result["risk_level"] == "unknown"
        assert result["risk_score"] is None


class TestHelpers:
    @pytest.mark.parametrize(
        ("level", "score"),
        [("critical", 90), ("high", 65), ("medium", 35), ("low", 10), ("unknown", None)],
    )
    def test_calculate_risk_score(self, level, score):
        service = SecurityService(session=_Session())
        assert service._calculate_risk_score(level) == score

    @pytest.mark.asyncio
    async def test_external_result_delegates_to_detector(self):
        class Detector:
            has_skillspector = True

            async def get_external_result(self, build_number):
                return {"build": build_number}

            async def fetch_external_report_md(self, build_number):
                return f"# report {build_number}"

        service = _service(Detector())
        assert await service.get_external_result(11) == {"build": 11}
        assert await service.get_external_report_md(11) == "# report 11"

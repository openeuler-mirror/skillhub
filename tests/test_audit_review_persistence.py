"""复核结果落库（persistence）测试。"""

import pytest

import src.security.audit_review.persistence as persistence
from src.security.audit_review.apply import ReviewApplication
from src.security.audit_review.persistence import (
    mark_skipped,
    persist,
    persist_partial,
    record_failure,
    report_fingerprint,
)


class _Result:
    def __init__(self, row=None, rowcount: int = 1):
        self._row = row
        self.rowcount = rowcount

    def first(self):
        return self._row


class _Session:
    def __init__(self, results, on_execute=None):
        self._results = list(results)
        self._on_execute = on_execute
        self.statements: list = []
        self.commits = 0

    async def execute(self, statement):
        self.statements.append(statement)
        if self._on_execute is not None:
            error = self._on_execute(len(self.statements))
            if error is not None:
                raise error
        return self._results.pop(0)

    async def commit(self):
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


@pytest.fixture
def fake_db(monkeypatch):
    """把 AsyncSessionLocal 换成可编排结果的假会话工厂。"""

    def install(results, on_execute=None):
        session = _Session(results, on_execute=on_execute)
        monkeypatch.setattr(persistence, "AsyncSessionLocal", lambda: session)
        return session

    return install


def _app(score=65):
    return ReviewApplication(
        details={"risk_level": "high", "llm_review": {"status": "reviewed"}},
        risk_signals=[{"id": "r1"}],
        risk_level="high",
        score=score,
        reviewed=1,
        confirmed=1,
        false_positives=0,
        skipped=0,
    )


def _report(scanned_at="2026-01-01T00:00:00"):
    return {"metadata": {"scanned_at": scanned_at}, "skill": {}}


class TestReportFingerprint:
    def test_prefers_metadata_then_skill(self):
        assert report_fingerprint({"metadata": {"scanned_at": "a"}}) == "a"
        assert report_fingerprint({"skill": {"scanned_at": "b"}}) == "b"

    def test_missing_returns_empty_string(self):
        assert report_fingerprint({}) == ""
        assert report_fingerprint({"metadata": "not-a-dict"}) == ""

    def test_non_string_values_are_coerced(self):
        assert report_fingerprint({"metadata": {"scanned_at": 123}}) == "123"


class TestPersist:
    @pytest.mark.asyncio
    async def test_missing_audit_is_skipped(self, fake_db):
        session = fake_db([_Result(None)])
        assert await persist({"id": 1}, _report(), _app()) == "skipped"
        assert session.commits == 0

    @pytest.mark.asyncio
    async def test_fingerprint_mismatch_discards_result(self, fake_db):
        details = {"skillspector_report": {"metadata": {"scanned_at": "old"}}}
        session = fake_db([_Result((details,))])
        assert await persist({"id": 1}, _report(), _app()) == "skipped"
        assert session.commits == 0

    @pytest.mark.asyncio
    async def test_successful_persist_updates_audit_and_skill(self, fake_db):
        details = {
            "skillspector_report": {"metadata": {"scanned_at": "2026-01-01T00:00:00"}},
            "risk_level": "low",
            "risk_signals": [],
        }
        session = fake_db([_Result((details,)), _Result(), _Result(rowcount=1)])
        status = await persist(
            {"id": 1, "resource_id": "skill-1"}, _report(), _app(score=65)
        )
        assert status == "reviewed"
        assert session.commits == 1

    @pytest.mark.asyncio
    async def test_skill_update_falls_back_to_version(self, fake_db):
        details = {"skillspector_report": {"metadata": {"scanned_at": "2026-01-01T00:00:00"}}}
        session = fake_db(
            [_Result((details,)), _Result(rowcount=0), _Result(rowcount=1)]
        )
        assert await persist({"id": 1, "resource_id": "v-1"}, _report(), _app()) == "reviewed"
        assert len(session.statements) == 3

    @pytest.mark.asyncio
    async def test_no_score_skips_skill_update(self, fake_db):
        details = {"skillspector_report": {"metadata": {"scanned_at": "2026-01-01T00:00:00"}}}
        session = fake_db([_Result((details,)), _Result()])
        application = _app(score=None)
        assert await persist({"id": 1}, _report(), application) == "reviewed"
        assert len(session.statements) == 2

    @pytest.mark.asyncio
    async def test_non_dict_details_are_treated_as_empty(self, fake_db):
        session = fake_db([_Result(("not-a-dict",)), _Result()])
        application = _app(score=None)
        # details 非 dict：指纹为空 -> 与报告指纹不一致，直接丢弃
        assert await persist({"id": 1}, _report(), application) == "skipped"
        assert session.commits == 0


class TestPersistPartial:
    @pytest.mark.asyncio
    async def test_missing_audit_returns_skipped(self, fake_db):
        fake_db([_Result(None)])
        assert await persist_partial(1, _report(), {"status": "partial"}) == "skipped"

    @pytest.mark.asyncio
    async def test_fingerprint_mismatch_discards_progress(self, fake_db):
        fake_db([_Result(({"skillspector_report": {"metadata": {"scanned_at": "old"}}},))])
        assert await persist_partial(1, _report(), {"status": "partial"}) == "skipped"

    @pytest.mark.asyncio
    async def test_successful_partial_write(self, fake_db):
        details = {"skillspector_report": {"metadata": {"scanned_at": "2026-01-01T00:00:00"}}}
        session = fake_db([_Result((details,)), _Result()])
        assert await persist_partial(1, _report(), {"status": "partial"}) == "partial"
        assert session.commits == 1

    @pytest.mark.asyncio
    async def test_write_failure_is_isolated(self, fake_db):
        fake_db(
            [_Result(({},)), _Result()],
            on_execute=lambda count: RuntimeError("db down"),
        )
        assert await persist_partial(1, _report(), {"status": "partial"}) == "failed"


class TestRecordFailure:
    @pytest.mark.asyncio
    async def test_missing_audit_is_noop(self, fake_db):
        session = fake_db([_Result(None)])
        await record_failure(1, "boom", model="m", context_mode="window")
        assert session.commits == 0

    @pytest.mark.asyncio
    async def test_records_failure_and_increments_attempts(self, fake_db):
        details = {
            "llm_review": {
                "attempts": 2,
                "started_at": "2026-01-01T00:00:00+08:00",
                "reviewed_count": 5,
                "ignored_field": "should-not-carry-over",
            }
        }
        session = fake_db([_Result((details,)), _Result()])
        await record_failure(
            1,
            "HTTP 500: boom",
            model="m",
            context_mode="window",
            context_stats={"context_source": "local"},
            reviewed_count=9,
            timezone="Asia/Shanghai",
        )
        assert session.commits == 1
        written = session.statements[-1].compile().params["details"]
        meta = written["llm_review"]
        assert meta["status"] == "failed"
        assert meta["attempts"] == 3
        assert meta["reviewed_count"] == 9
        assert meta["error"] == "HTTP 500: boom"
        assert meta["context_source"] == "local"
        assert "ignored_field" not in meta
        assert meta["updated_at"].startswith("20")

    @pytest.mark.asyncio
    async def test_error_text_is_truncated(self, fake_db):
        session = fake_db([_Result(({},)), _Result()])
        await record_failure(1, "x" * 1000, model="m", context_mode="window")
        meta = session.statements[-1].compile().params["details"]["llm_review"]
        assert len(meta["error"]) == 500

    @pytest.mark.asyncio
    async def test_database_error_is_swallowed(self, fake_db):
        fake_db(
            [_Result(({},))],
            on_execute=lambda count: RuntimeError("db down"),
        )
        await record_failure(1, "boom", model="m", context_mode="window")


class TestMarkSkipped:
    @pytest.mark.asyncio
    async def test_missing_audit_is_noop(self, fake_db):
        session = fake_db([_Result(None)])
        await mark_skipped(1, "deadline")
        assert session.commits == 0

    @pytest.mark.asyncio
    async def test_marks_skipped_with_reason(self, fake_db):
        session = fake_db([_Result(({"other": 1},)), _Result()])
        await mark_skipped(1, "deadline", timezone="Asia/Shanghai")
        meta = session.statements[-1].compile().params["details"]["llm_review"]
        assert meta["status"] == "skipped"
        assert meta["reason"] == "deadline"
        assert session.commits == 1

    @pytest.mark.asyncio
    async def test_database_error_is_swallowed(self, fake_db):
        fake_db(
            [_Result(({},))],
            on_execute=lambda count: RuntimeError("db down"),
        )
        await mark_skipped(1, "deadline")

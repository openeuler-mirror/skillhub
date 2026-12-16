"""下载量估算与仓库热度采集测试。"""

from types import SimpleNamespace

import httpx
import pytest

import src.skills.popularity as popularity
from src.skills.popularity import (
    PopularityCollector,
    PopularityError,
    PopularityFetcher,
    allocate_skill_downloads,
    category_weight,
    estimate_repo_downloads,
    repo_type_weights,
    risk_weight,
    star_tier_factor,
)


class TestWeights:
    def test_repo_type_weights_fallback(self):
        assert repo_type_weights("enterprise")["stars"] == 3.0
        assert repo_type_weights("unknown-type") == repo_type_weights("openeuler")

    @pytest.mark.parametrize(
        ("stars", "expected"),
        [(0, 1.0), (999, 1.0), (1_000, 0.80), (10_000, 0.60), (100_000, 0.35)],
    )
    def test_star_tier_factor(self, stars, expected):
        assert star_tier_factor(stars) == expected

    def test_estimate_repo_downloads_saturates(self):
        # 低星仓库每个 star 全额折算
        assert estimate_repo_downloads(100, 0, 0, "openeuler") == 200
        # 高星仓库按 0.35 折算
        assert estimate_repo_downloads(100_000, 0, 0, "openeuler") == 70_000
        # forks / watchers 使用类型权重，不受星级影响
        assert estimate_repo_downloads(0, 10, 10, "enterprise") == 25

    def test_category_weight(self):
        assert category_weight("AI") == 1.8
        assert category_weight(None) == 1.0
        assert category_weight("unknown") == 1.0

    @pytest.mark.parametrize(
        ("score", "expected"),
        [(None, 1.0), (0, 1.0), (50, 0.6), (100, 0.2), (200, 0.2)],
    )
    def test_risk_weight(self, score, expected):
        assert risk_weight(score) == pytest.approx(expected)


class TestAllocate:
    def test_empty_skills(self):
        assert allocate_skill_downloads(100, []) == {}

    def test_conserves_total_and_skips_missing_ids(self):
        skills = [
            SimpleNamespace(skill_id="a", category="AI", risk_score=None, download_count=0),
            SimpleNamespace(skill_id="b", category="Data", risk_score=80, download_count=0),
            SimpleNamespace(skill_id="", category="AI", risk_score=None, download_count=0),
        ]
        allocations = allocate_skill_downloads(1000, skills)
        assert set(allocations) == {"a", "b"}
        assert sum(allocations.values()) == 1000
        # 低风险 skill 分到更多下载量
        assert allocations["a"] > allocations["b"]

    def test_existing_download_count_is_never_decreased(self):
        skills = [
            SimpleNamespace(skill_id="a", category="AI", risk_score=None, download_count=999),
            SimpleNamespace(skill_id="b", category="Data", risk_score=None, download_count=0),
        ]
        allocations = allocate_skill_downloads(100, skills)
        assert allocations["a"] == 999

    def test_jitter_is_stable_per_skill(self):
        assert popularity._deterministic_jitter("skill-x") == popularity._deterministic_jitter(
            "skill-x"
        )
        assert popularity._deterministic_jitter("skill-x") > 0
        assert popularity._deterministic_jitter("skill-x") != popularity._deterministic_jitter(
            "skill-y"
        )

    def test_zero_total_returns_zeros(self):
        skills = [SimpleNamespace(skill_id="a", category="AI", risk_score=None, download_count=0)]
        assert allocate_skill_downloads(0, skills) == {"a": 0}


class TestIntValue:
    @pytest.mark.parametrize(
        ("data", "expected"),
        [({"a": 3}, 3), ({"a": "7"}, 7), ({"a": "abc"}, 0), ({}, 0), ({"a": None}, 0)],
    )
    def test_int_value(self, data, expected):
        assert popularity._int_value(data, "a") == expected

    def test_int_value_falls_back_to_second_key(self):
        assert popularity._int_value({"b": 5}, "a", "b") == 5


def _fake_response(status: int, payload=None, text: str = ""):
    return SimpleNamespace(
        status_code=status,
        text=text,
        json=lambda: payload if payload is not None else {},
    )


class _FakeClient:
    def __init__(self, response=None, error: Exception | None = None, captured=None, **kwargs):
        self._response = response
        self._error = error
        self._captured = captured if captured is not None else {}
        self._captured["headers"] = kwargs.get("headers")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, url):
        self._captured["url"] = url
        if self._error is not None:
            raise self._error
        return self._response


@pytest.fixture
def fake_httpx(monkeypatch):
    captured: dict = {}
    state: dict = {"response": None, "error": None}

    class Client(_FakeClient):
        def __init__(self, **kwargs):
            super().__init__(
                response=state["response"],
                error=state["error"],
                captured=captured,
                **kwargs,
            )

    monkeypatch.setattr(
        popularity,
        "httpx",
        SimpleNamespace(
            AsyncClient=Client,
            RequestError=httpx.RequestError,
        ),
    )
    return SimpleNamespace(captured=captured, state=state, Client=Client)


class TestFetcher:
    def test_headers_carry_token_when_configured(self):
        fetcher = PopularityFetcher()
        fetcher.github_token = "gh"
        fetcher.atomgit_token = "ag"
        assert fetcher._github_headers()["Authorization"] == "Bearer gh"
        assert fetcher._atomgit_headers()["PRIVATE-TOKEN"] == "ag"

    def test_headers_without_token(self):
        fetcher = PopularityFetcher()
        fetcher.github_token = None
        fetcher.atomgit_token = None
        assert "Authorization" not in fetcher._github_headers()
        assert "PRIVATE-TOKEN" not in fetcher._atomgit_headers()

    @pytest.mark.asyncio
    async def test_unsupported_source_raises(self):
        with pytest.raises(PopularityError, match="Unsupported"):
            await PopularityFetcher().fetch("https://example.com/o/r", "gitlab")

    @pytest.mark.asyncio
    async def test_github_success(self, fake_httpx):
        fake_httpx.state["response"] = _fake_response(
            200,
            {
                "stargazers_count": 10,
                "forks_count": 2,
                "watchers_count": 1,
            },
        )
        result = await PopularityFetcher().fetch("https://github.com/owner/repo", "github")
        assert (result.stars, result.forks, result.watchers) == (10, 2, 1)
        assert fake_httpx.captured["url"] == "https://api.github.com/repos/owner/repo"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "message"),
        [(404, "not found"), (429, "rate-limited"), (500, "returned 500")],
    )
    async def test_github_error_statuses(self, fake_httpx, status, message):
        fake_httpx.state["response"] = _fake_response(status, text="err")
        with pytest.raises(PopularityError, match=message):
            await PopularityFetcher().fetch("https://github.com/owner/repo", "github")

    @pytest.mark.asyncio
    async def test_github_request_error_is_wrapped(self, fake_httpx):
        fake_httpx.state["error"] = httpx.ConnectError(
            "boom", request=httpx.Request("GET", "https://api.github.com")
        )
        with pytest.raises(PopularityError, match="request failed"):
            await PopularityFetcher().fetch("https://github.com/owner/repo", "github")

    @pytest.mark.asyncio
    async def test_atomgit_success(self, fake_httpx):
        fake_httpx.state["response"] = _fake_response(
            200,
            {"star_count": 5, "forks_count": 1, "watch_count": 2},
        )
        result = await PopularityFetcher().fetch("https://atomgit.com/owner/repo", "atomgit")
        assert (result.stars, result.forks, result.watchers) == (5, 1, 2)
        assert fake_httpx.captured["url"] == "https://api.atomgit.com/api/v5/repos/owner/repo"

    @pytest.mark.asyncio
    async def test_atomgit_not_found(self, fake_httpx):
        fake_httpx.state["response"] = _fake_response(404, text="missing")
        with pytest.raises(PopularityError, match="not found"):
            await PopularityFetcher().fetch("https://atomgit.com/owner/repo", "atomgit")

    @pytest.mark.asyncio
    async def test_atomgit_non_200(self, fake_httpx):
        fake_httpx.state["response"] = _fake_response(503, text="down")
        with pytest.raises(PopularityError, match="returned 503"):
            await PopularityFetcher().fetch("https://atomgit.com/owner/repo", "atomgit")


class TestCollector:
    def test_source_for_url(self):
        assert PopularityCollector._source_for_url("https://github.com/o/r") == "github"
        assert PopularityCollector._source_for_url("https://atomgit.com/o/r") == "atomgit"

    def test_source_for_unknown_url_raises(self):
        with pytest.raises(PopularityError, match="Cannot determine source"):
            PopularityCollector._source_for_url("https://example.com/o/r")

    def test_parse_repo_list_dedupes_and_tags_types(self, monkeypatch):
        config = {
            "community": [{"url": "https://github.com/o/community"}],
            "personal": [{"url": "https://github.com/o/personal"}],
            "enterprise": [
                {"url": "https://atomgit.com/o/enterprise"},
                {"url": "https://github.com/o/community"},
                {"nourl": True},
                "not-a-dict",
            ],
        }
        monkeypatch.setattr(
            "src.skills.config.load_crawler_config",
            lambda path: config,
        )
        collector = PopularityCollector(fetcher=None)
        repos = collector._parse_repo_list(None)
        assert repos == [
            ("https://github.com/o/community", "community"),
            ("https://github.com/o/personal", "personal"),
            ("https://atomgit.com/o/enterprise", "enterprise"),
        ]

    @pytest.mark.asyncio
    async def test_collect_filters_by_source_and_skips_failures(self, monkeypatch):
        class Fetcher:
            async def fetch(self, url, source):
                if "bad" in url:
                    raise PopularityError("nope")
                return popularity.RepoPopularity(url=url, source=source, stars=1)

        collector = PopularityCollector(fetcher=Fetcher())
        monkeypatch.setattr(
            collector,
            "_parse_repo_list",
            lambda path: [
                ("https://github.com/o/good", "community"),
                ("https://github.com/o/bad", "community"),
                ("https://atomgit.com/o/good", "community"),
            ],
        )
        results = await collector.collect(only="github")
        assert [(r.url, r.repo_type) for r in results] == [
            ("https://github.com/o/good", "community")
        ]

    @pytest.mark.asyncio
    async def test_collect_returns_empty_without_repos(self, monkeypatch):
        collector = PopularityCollector(fetcher=SimpleNamespace())
        monkeypatch.setattr(collector, "_parse_repo_list", lambda path: [])
        assert await collector.collect() == []

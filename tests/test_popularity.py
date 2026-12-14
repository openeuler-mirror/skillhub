from types import SimpleNamespace

import pytest

from src.skills.popularity import (
    DEFAULT_REPO_TYPE,
    PopularityCollector,
    PopularityError,
    PopularityFetcher,
    _int_value,
    allocate_skill_downloads,
    category_weight,
    estimate_repo_downloads,
    repo_type_weights,
    risk_weight,
    star_tier_factor,
)


def test_repo_type_weights_falls_back_to_default_for_unknown_type():
    assert repo_type_weights("enterprise")["stars"] == 3.0
    assert repo_type_weights("unknown-type") == repo_type_weights(DEFAULT_REPO_TYPE)


@pytest.mark.parametrize(
    ("stars", "expected"),
    [(0, 1.0), (999, 1.0), (1_000, 0.8), (10_000, 0.6), (100_000, 0.35)],
)
def test_star_tier_factor_applies_saturation_thresholds(stars, expected):
    assert star_tier_factor(stars) == expected


def test_estimate_repo_downloads_combines_weighted_metrics():
    # personal: stars * 1.0 * 1.0 + forks * 0.5 + watchers * 0.3
    assert estimate_repo_downloads(100, 10, 10, "personal") == 108


def test_estimate_repo_downloads_uses_star_tier_factor():
    low = estimate_repo_downloads(999, 0, 0, "personal")
    high = estimate_repo_downloads(1_000, 0, 0, "personal")

    assert low == 999
    assert high == 800


def test_category_weight_defaults_to_others():
    assert category_weight("AI") == 1.8
    assert category_weight("Unknown") == category_weight("others")
    assert category_weight(None) == 1.0


@pytest.mark.parametrize(
    ("risk_score", "expected"),
    [(None, 1.0), (0, 1.0), (50, 0.6), (100, 0.2), (500, 0.2)],
)
def test_risk_weight_scales_down_with_risk_and_clamps_at_min(risk_score, expected):
    assert risk_weight(risk_score) == pytest.approx(expected)


def test_allocate_skill_downloads_conserves_total_and_is_deterministic():
    skills = [
        SimpleNamespace(skill_id="github:o/r/a", category="AI", risk_score=0, download_count=0),
        SimpleNamespace(skill_id="github:o/r/b", category="Backend", risk_score=50, download_count=0),
        SimpleNamespace(skill_id="github:o/r/c", category=None, risk_score=None, download_count=0),
    ]

    first = allocate_skill_downloads(101, skills)
    second = allocate_skill_downloads(101, skills)

    assert sum(first.values()) == 101
    assert first == second
    assert set(first) == {"github:o/r/a", "github:o/r/b", "github:o/r/c"}
    assert all(count >= 0 for count in first.values())


def test_allocate_skill_downloads_never_decreases_existing_counts():
    skills = [
        SimpleNamespace(skill_id="github:o/r/a", category="AI", risk_score=0, download_count=0),
        SimpleNamespace(skill_id="github:o/r/b", category="others", risk_score=100, download_count=90),
    ]

    allocations = allocate_skill_downloads(10, skills)

    assert allocations["github:o/r/b"] == 90


def test_allocate_skill_downloads_skips_records_without_skill_id():
    skills = [
        SimpleNamespace(skill_id=None, category="AI", risk_score=0, download_count=0),
        SimpleNamespace(skill_id="github:o/r/a", category="AI", risk_score=0, download_count=0),
    ]

    allocations = allocate_skill_downloads(10, skills)

    assert allocations == {"github:o/r/a": 10}


def test_allocate_skill_downloads_handles_empty_skill_list():
    assert allocate_skill_downloads(100, []) == {}


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"star_count": 5}, 5),
        ({"stargazers_count": "7"}, 7),
        ({"star_count": "not-a-number", "stargazers_count": 3}, 3),
        ({}, 0),
    ],
)
def test_int_value_supports_int_and_numeric_string_fallbacks(data, expected):
    assert _int_value(data, "star_count", "stargazers_count") == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/owner/repo", "github"),
        ("https://atomgit.com/owner/repo", "atomgit"),
        ("https://gitcode.com/owner/repo", "atomgit"),
        ("https://gitee.com/owner/repo", "gitee"),
    ],
)
def test_collector_source_for_url(url, expected):
    assert PopularityCollector._source_for_url(url) == expected


def test_collector_source_for_unsupported_host_raises():
    with pytest.raises(PopularityError):
        PopularityCollector._source_for_url("https://example.com/owner/repo")


async def test_fetcher_rejects_unsupported_source():
    with pytest.raises(PopularityError):
        await PopularityFetcher().fetch("https://github.com/owner/repo", "gitlab")

import pytest

from src.core.categories import CANONICAL_CATEGORIES, CATEGORY_LABELS, category_label


@pytest.mark.parametrize(
    ("category_key", "expected"),
    [
        ("Research and Design", "研究设计"),
        ("Development and Build", "开发构建"),
        ("Security Hardening", "安全加固"),
        ("others", "其他分类"),
    ],
)
def test_category_label_returns_chinese_label_for_canonical_keys(category_key, expected):
    assert category_label(category_key) == expected


@pytest.mark.parametrize("category_key", [None, ""])
def test_category_label_returns_empty_string_for_missing_key(category_key):
    assert category_label(category_key) == ""


def test_category_label_falls_back_to_raw_key_for_unknown_category():
    assert category_label("Some New Category") == "Some New Category"


def test_canonical_categories_match_label_mapping():
    assert CANONICAL_CATEGORIES == list(CATEGORY_LABELS.keys())
    assert len(CANONICAL_CATEGORIES) == len(set(CANONICAL_CATEGORIES))


def test_every_canonical_category_has_a_non_empty_label():
    assert all(CATEGORY_LABELS[key] for key in CANONICAL_CATEGORIES)

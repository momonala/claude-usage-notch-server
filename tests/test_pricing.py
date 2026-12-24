"""Prices are checked against https://platform.claude.com/docs/en/about-claude/pricing."""

import pytest

from src.pricing import Tokens
from src.pricing import cost_by_category
from src.pricing import model_label
from src.pricing import rates_for

MILLION_EACH = Tokens(
    input=1_000_000, output=1_000_000, cache_write=2_000_000, cache_write_1h=1_000_000, cache_read=1_000_000
)


def test_each_category_uses_its_own_price():
    assert cost_by_category("claude-opus-5-6", MILLION_EACH) == pytest.approx(
        {"input": 4.0, "output": 20.0, "cache_write": 5.0 + 8.0, "cache_read": 0.20}
    )


def test_haiku_5_5_costs_more_for_long_prompts_and_other_models_do_not():
    assert cost_by_category("claude-haiku-5-5", MILLION_EACH, long_prompt=True)["input"] == 0.50
    assert cost_by_category("claude-haiku-5-5", MILLION_EACH)["input"] == 0.10
    assert rates_for("claude-opus-5-6", long_prompt=True) == rates_for("claude-opus-5-6")


def test_versions_are_priced_separately_and_dated_snapshots_share_a_price():
    assert rates_for("claude-opus-5-5").input == 4.0
    assert rates_for("claude-opus-5").input == 5.0
    assert rates_for("claude-haiku-4-5-20251001") == rates_for("claude-haiku-4-5")


def test_an_unlisted_model_has_no_price():
    assert rates_for("claude-opus-5-9") is None
    assert sum(cost_by_category("claude-opus-5-9", MILLION_EACH).values()) == 0


def test_model_labels():
    assert model_label("claude-opus-5-5") == "Opus 5.5"
    assert model_label("claude-haiku-4-5-20251001") == "Haiku 4.5"
    assert model_label("claude-opus-5") == "Opus 5"
    assert model_label("<synthetic>") == "<synthetic>"
